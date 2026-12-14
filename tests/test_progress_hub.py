"""T06 AC1: progress is coalesced before the GUI; statuses never wait.

Covers the global <=10 batches/second cadence over ten seconds of 400
changes/second across both directions, exactly-once ordered status delivery
with immediate wake-up, backlog bounds for a slow consumer, and version
ordering with post-terminal rejection.
"""

from __future__ import annotations

import threading
import time

import pytest

from openwopan.tasks.progress_hub import (
    PROGRESS_BATCH_INTERVAL_SECONDS,
    ProgressHub,
    ProgressSnapshot,
)


def _p(
    direction: str,
    task_id: str,
    bytes_done: int,
    *,
    version: int = 0,
    status: str | None = None,
    terminal: bool = False,
) -> ProgressSnapshot:
    return ProgressSnapshot(
        direction=direction,
        task_id=task_id,
        bytes_done=bytes_done,
        version=version,
        status=status,
        terminal=terminal,
    )


def _wait_until(predicate, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.001)
    raise AssertionError("condition not reached in time")


class Recorder:
    """Hub sink that timestamps every delivery; optionally a slow consumer."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.batches: list[tuple[float, list[ProgressSnapshot]]] = []
        self.statuses: list[tuple[float, ProgressSnapshot]] = []
        self.delay_seconds = 0.0

    def progress(self, snapshots: list[ProgressSnapshot]) -> None:
        with self._lock:
            self.batches.append((time.monotonic(), snapshots))
        if self.delay_seconds:
            time.sleep(self.delay_seconds)

    def status(self, snapshot: ProgressSnapshot) -> None:
        with self._lock:
            self.statuses.append((time.monotonic(), snapshot))

    def batch_times(self) -> list[float]:
        with self._lock:
            return [timestamp for timestamp, _ in self.batches]

    def progress_events(self) -> list[tuple[float, ProgressSnapshot]]:
        with self._lock:
            return [
                (timestamp, snapshot) for timestamp, batch in self.batches for snapshot in batch
            ]

    def progress_values(self) -> list[int]:
        return [snapshot.bytes_done for _, snapshot in self.progress_events()]

    def last_delivered(self) -> dict[tuple[str, str], int]:
        return {
            (snapshot.direction, snapshot.task_id): snapshot.bytes_done
            for _, snapshot in self.progress_events()
        }


@pytest.fixture
def hub_factory():
    hubs: list[ProgressHub] = []

    def make(recorder: Recorder) -> ProgressHub:
        hub = ProgressHub(recorder.progress, recorder.status)
        hubs.append(hub)
        return hub

    yield make
    for hub in hubs:
        hub.close()


def test_ten_seconds_of_400_changes_per_second_stays_within_ten_batches(
    hub_factory,
) -> None:
    recorder = Recorder()
    hub = hub_factory(recorder)
    keys = [("download", f"d{i}") for i in range(4)] + [("upload", f"u{i}") for i in range(4)]
    last_submitted: dict[tuple[str, str], int] = {}
    started = time.monotonic()
    for change in range(4000):
        target = started + change / 400.0
        now = time.monotonic()
        if target > now:
            time.sleep(target - now)
        direction, task_id = keys[change % len(keys)]
        last_submitted[(direction, task_id)] = change
        hub.submit_progress(_p(direction, task_id, change, version=change + 1))
    assert time.monotonic() - started >= 9.0

    _wait_until(lambda: recorder.last_delivered() == last_submitted)
    times = recorder.batch_times()
    for index, window_start in enumerate(times):
        in_window = sum(1 for value in times[index:] if window_start <= value < window_start + 1.0)
        assert in_window <= 10
    # 每秒最多约 10 批、每批每任务一条 → 4000 次变化远少于 2000 条投递。
    assert 0 < len(recorder.progress_events()) < 2000


def test_status_transitions_are_immediate_ordered_and_discard_pending_progress(
    hub_factory,
) -> None:
    recorder = Recorder()
    hub = hub_factory(recorder)
    submitted: list[tuple[float, str, str]] = []
    names = ["已暂停", "失败", "已取消", "已完成"]
    terminal = {"失败", "已取消", "已完成"}
    for step in range(20):
        direction = "download" if step % 2 == 0 else "upload"
        task_id = f"task-{step}"
        hub.submit_progress(_p(direction, task_id, step * 10 - 1, version=step * 2 + 1))
        status = names[step % len(names)]
        hub.submit_status(
            _p(
                direction,
                task_id,
                step * 10,
                version=step * 2 + 2,
                status=status,
                terminal=status in terminal,
            )
        )
        submitted.append((time.monotonic(), task_id, status))

    _wait_until(lambda: len(recorder.statuses) == 20)
    received = recorder.statuses
    assert [snapshot.task_id for _, snapshot in received] == [
        task_id for _, task_id, _ in submitted
    ]
    assert [snapshot.status for _, snapshot in received] == [status for _, _, status in submitted]
    assert [snapshot.bytes_done for _, snapshot in received] == [step * 10 for step in range(20)]
    for (submitted_at, _, _), (received_at, _) in zip(submitted, received, strict=True):
        assert received_at - submitted_at < PROGRESS_BATCH_INTERVAL_SECONDS

    # The pre-status progress (bytes-1) was dropped: no progress snapshot for
    # a status task may be delivered after that task's status.
    status_at = {snapshot.task_id: timestamp for timestamp, snapshot in received}
    for timestamp, snapshot in recorder.progress_events():
        if snapshot.task_id in status_at:
            assert timestamp < status_at[snapshot.task_id]


def test_slow_consumer_bounds_backlog_to_one_snapshot_per_active_task(
    hub_factory,
) -> None:
    recorder = Recorder()
    recorder.delay_seconds = 0.3
    hub = hub_factory(recorder)
    keys = [f"t{i}" for i in range(4)]
    last_submitted: dict[str, int] = {}
    max_pending = 0
    started = time.monotonic()
    change = 0
    while time.monotonic() - started < 1.0:
        task_id = keys[change % len(keys)]
        last_submitted[task_id] = change
        hub.submit_progress(_p("download", task_id, change, version=change + 1))
        max_pending = max(max_pending, hub.pending_count())
        change += 1
    assert change > 100
    assert max_pending <= len(keys)
    expected = {("download", task_id): value for task_id, value in last_submitted.items()}
    _wait_until(lambda: recorder.last_delivered() == expected, timeout=5.0)
    assert len(recorder.progress_events()) <= len(keys) * 8


def test_older_versions_and_post_terminal_progress_are_rejected(hub_factory) -> None:
    recorder = Recorder()
    hub = hub_factory(recorder)
    hub.submit_progress(_p("download", "d", 500, version=5))
    hub.submit_progress(_p("download", "d", 300, version=3))
    _wait_until(lambda: recorder.progress_values())
    assert recorder.progress_values() == [500]

    hub.submit_status(_p("download", "d", 600, version=6, status="已完成", terminal=True))
    hub.submit_progress(_p("download", "d", 700, version=7))
    _wait_until(lambda: recorder.statuses)
    deadline = time.monotonic() + 0.2
    while time.monotonic() < deadline:
        assert hub.pending_count() == 0
        time.sleep(0.01)
    assert recorder.progress_values() == [500]

    # A resume/retry opens a new non-terminal status; progress flows again.
    hub.submit_status(_p("download", "d", 600, version=8, status="等待中"))
    hub.submit_progress(_p("download", "d", 650, version=9))
    _wait_until(lambda: 650 in recorder.progress_values())


def test_statuses_are_never_version_dropped(hub_factory) -> None:
    """进度只能被更新的进度覆盖；真实状态转换绝不能被版本比较吞掉。"""
    recorder = Recorder()
    hub = hub_factory(recorder)
    hub.submit_progress(_p("download", "d", 900, version=9))
    # 同一任务的状态即使版本号较小也必须送达（引擎按序发出，丢弃就是丢转换）。
    hub.submit_status(_p("download", "d", 10, version=2, status="已暂停"))
    _wait_until(lambda: recorder.statuses)
    assert [snapshot.status for _, snapshot in recorder.statuses] == ["已暂停"]
    # 状态之后，仍在途的旧进度（版本 8 < 高水位 9）继续被拒绝。
    hub.submit_progress(_p("download", "d", 800, version=8))
    deadline = time.monotonic() + 0.2
    while time.monotonic() < deadline:
        assert hub.pending_count() == 0
        time.sleep(0.01)
    assert 800 not in recorder.progress_values()


def test_close_is_idempotent_and_drops_pending_work() -> None:
    # 从未提交过任何快照：close 不启动线程，也没有可等待的对象。
    ProgressHub(list.append, lambda _snapshot: None).close()
    batches: list[list[ProgressSnapshot]] = []
    hub = ProgressHub(batches.append, lambda _snapshot: None)
    for change in range(10):
        hub.submit_progress(_p("upload", "u", change, version=change + 1))
    hub.close(wait=False)
    hub.close()
    hub.submit_progress(_p("upload", "u", 99))
    hub.submit_status(_p("upload", "u", 10, status="已完成"))
    assert hub.pending_count() == 0
    assert all(snapshot.bytes_done != 99 for batch in batches for snapshot in batch)


def test_failing_sink_does_not_kill_the_worker() -> None:
    delivered: list[int] = []

    def progress(snapshots: list[ProgressSnapshot]) -> None:
        delivered.extend(snapshot.bytes_done for snapshot in snapshots)
        if len(delivered) == 1:
            raise RuntimeError("sink exploded")

    hub = ProgressHub(progress, lambda _snapshot: None)
    try:
        hub.submit_progress(_p("download", "d", 1, version=1))
        _wait_until(lambda: delivered)
        hub.submit_progress(_p("download", "d", 2, version=2))
        _wait_until(lambda: delivered == [1, 2])
    finally:
        hub.close()


def test_batches_never_come_closer_than_one_interval() -> None:
    times: list[float] = []
    hub = ProgressHub(lambda _batch: times.append(time.monotonic()), lambda _s: None)
    try:
        deadline = time.monotonic() + 0.75
        change = 0
        while time.monotonic() < deadline:
            change += 1
            hub.submit_progress(_p("upload", "u", change, version=change))
            time.sleep(0.005)
        _wait_until(lambda: len(times) >= 2)
    finally:
        hub.close()
    gaps = [later - earlier for earlier, later in zip(times, times[1:], strict=False)]
    assert gaps and min(gaps) >= PROGRESS_BATCH_INTERVAL_SECONDS * 0.9
