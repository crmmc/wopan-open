"""Sustained transfer/enqueue child measurement (part of the T01 benchmark).

One process drives the real transfer center for a fixed window and streams
16 ms heartbeat samples to ``--samples``. Accounting follows R1/R3:
success_count counts rows that actually reached 已完成, failure_count counts
rows settled at 失败/已取消/已暂停, valid bytes are the finished files' own
sizes, and each direction's throughput uses that direction's real start/end.
"""

from __future__ import annotations

import argparse
import time
from pathlib import Path
from typing import Any

import benchmark_fixtures as fx
import benchmark_harness as bh
import benchmark_metrics as bm
import benchmark_probe as probe

# Statuses that end this benchmark's wait for one row. 已暂停 settles the wait
# but is *not* a failure: the product parks a resumable upload rejection at
# 已暂停 ("应用中断，已暂停"), so it is reported in its own counter (R1 keeps
# failure_count to 失败/已取消 only).
SETTLED_STATUSES = ("已完成", "失败", "已取消", "已暂停")
FAILURE_STATUSES = ("失败", "已取消")
# A rejected upload retries every part four times before the row turns 失败
# (~16 s measured), so the settle wait must outlast that retry budget.
SETTLE_WAIT_S = 20.0


def _completed_size(record: Any) -> int:
    """Real on-disk size of a finished transfer (valid bytes, not request bytes)."""
    path = record.target_path
    try:
        return path.stat().st_size if path is not None and path.exists() else int(record.size or 0)
    except OSError:
        return int(record.size or 0)


def new_stat() -> dict[str, Any]:
    return {"start": None, "end": None, "completed": 0, "failed": 0, "paused": 0,
            "unsettled": 0, "bytes": 0, "outcomes": {}}


def direction_elapsed(stat: dict[str, Any]) -> float:
    if stat["start"] is None or stat["end"] is None:
        return 0.0
    return max(0.0, stat["end"] - stat["start"])


def account_results(records: list[Any], seen: dict[str, str], stat: dict[str, Any]) -> None:
    """Collect every settled result exactly once; nothing is silently dropped.

    已完成 counts as success and contributes its real file bytes. 失败 / 已取消
    count as failures. 已暂停 settles the wait but lands in its own ``paused``
    counter: the product parks a resumable upload rejection there ("应用中断，
    已暂停"), so it must stay visible without being mislabelled a failure.
    Still-running rows stay pending for the next pass.
    """
    for record in records:
        if record.task_id in seen or record.status not in SETTLED_STATUSES:
            continue
        seen[record.task_id] = record.status
        stat["end"] = time.perf_counter()
        stat["outcomes"][record.status] = stat["outcomes"].get(record.status, 0) + 1
        if record.status == "已完成":
            stat["completed"] += 1
            stat["bytes"] += _completed_size(record)
        elif record.status == "已暂停":
            stat["paused"] += 1
        else:
            stat["failed"] += 1


def _all_settled(window: Any) -> bool:
    rows = [*window.transfer_interface.download_records,
            *window.transfer_interface.upload_records]
    return all(r.status in SETTLED_STATUSES for r in rows)


def _mark_unsettled(window: Any, seen: dict[str, str], *stats: dict[str, Any]) -> None:
    """Rows still running when the window closes are counted, never dropped.

    They are not failures — no terminal result was observed — so they get
    their own ``unsettled`` counter and outcome key instead of inflating the
    failure count (R1: an empty result is still never a success).
    """
    for direction, stat in zip(("download", "upload"), stats, strict=True):
        records = getattr(window.transfer_interface, f"{direction}_records")
        for record in records:
            if record.task_id in seen or record.status in SETTLED_STATUSES:
                continue
            seen[record.task_id] = "未结算"
            stat["unsettled"] += 1
            stat["outcomes"]["未结算"] = stat["outcomes"].get("未结算", 0) + 1


def _download_done(window: Any) -> bool:
    """True once at least one download row settled (success, failure or pause)."""
    return any(r.status in SETTLED_STATUSES
               for r in window.transfer_interface.download_records)


def _upload_done(window: Any, name: str) -> bool:
    """True once this upload has a row and that row settled (success or not)."""
    records = [r for r in window.transfer_interface.upload_records if r.name == name]
    return bool(records) and all(r.status in SETTLED_STATUSES for r in records)


def _run_transfer(window: Any, app: Any, work: Path, started: float, duration: float,
                  download: dict[str, Any], upload: dict[str, Any],
                  seen: dict[str, str]) -> int:
    """Drive downloads and uploads together for ``duration`` seconds; return attempts."""
    target, attempts, size = work / "downloads" / "bench.bin", 0, 1024 * 1024
    while time.monotonic() - started < duration:
        target.unlink(missing_ok=True)
        row = next((i for i, it in enumerate(window.displayed_items())
                    if it.kind.value == "file"), 0)
        download["start"] = download["start"] or time.perf_counter()
        window.download_displayed_item(row, target)
        bh.pump(app, 0.2)
        up = work / "uploads_in" / f"up-{attempts}.bin"
        up.parent.mkdir(parents=True, exist_ok=True)
        up.write_bytes(b"u" * size)
        upload["start"] = upload["start"] or time.perf_counter()
        window.handle_upload_drop((up,))
        up_name = up.name
        attempts += 1
        bh.pump(app, duration,
                lambda n=up_name: _download_done(window) and _upload_done(window, n))
        account_results(window.transfer_interface.download_records, seen, download)
        account_results(window.transfer_interface.upload_records, seen, upload)
        window.transfer_interface.remove_records(
            "download", {r.task_id for r in window.transfer_interface.download_records
                         if r.status == "已完成"})
    return attempts


def child_stream(args: argparse.Namespace) -> dict[str, Any]:
    """Sustained transfer/enqueue load with heartbeat samples streamed to --samples."""
    window, source, app, work, header, files = fx.stream_rig(args)
    enqueue = args.scenario.startswith("enqueue")
    beat = bh.Heartbeat()
    interface = probe.transfer_interface(window)
    spy = bh.PaintCounter(probe.file_table_viewport(window))
    before = bm.snapshot()
    download, upload, seen = new_stat(), new_stat(), {}
    try:
        started = time.perf_counter()
        beat.start()
        bh.pump(app, 0.05)
        if enqueue:
            upload["start"] = time.perf_counter()
            window.handle_upload_drop(files)
            attempts = 1
            while time.perf_counter() - started < args.duration:
                attempts += 1
                bh.pump(app, 1.0)
                account_results(window.transfer_interface.upload_records, seen, upload)
        else:
            attempts = _run_transfer(window, app, work, started, args.duration,
                                     download, upload, seen)
        # Settle wait is part of the measured window: a rejection retries for
        # ~16 s, and its terminal status is the result this round must record.
        bh.pump(app, SETTLE_WAIT_S, lambda: _all_settled(window))
        account_results(window.transfer_interface.download_records, seen, download)
        account_results(window.transfer_interface.upload_records, seen, upload)
        _mark_unsettled(window, seen, download, upload)
        gaps = beat.stop()
        elapsed = time.perf_counter() - started
        rows = bh.heartbeat_rows(gaps, header)
        completed = download["completed"] + upload["completed"]
        failed = download["failed"] + upload["failed"]
        if completed == 0 and failed == 0:
            failed = 1  # an empty result is a failure, never a success (R1)
        valid_bytes = download["bytes"] + upload["bytes"]
        metrics = bm.delta(before, paint_events=spy.count, scan_rows=0)
        summary = {
            "success_count": completed, "failure_count": failed, "valid_bytes": valid_bytes,
            "download_bytes": download["bytes"], "upload_bytes": upload["bytes"],
            "download_elapsed_s": round(direction_elapsed(download), 4),
            "upload_elapsed_s": round(direction_elapsed(upload), 4),
            "download_completed": download["completed"],
            "download_failed": download["failed"],
            "upload_completed": upload["completed"], "upload_failed": upload["failed"],
            "download_paused": download["paused"], "upload_paused": upload["paused"],
            "download_unsettled": download["unsettled"],
            "upload_unsettled": upload["unsettled"],
            "download_outcomes": download["outcomes"], "upload_outcomes": upload["outcomes"],
            "enqueued": len(interface.upload_records),
            "accepted_uploads": len(source.state.accepted_uploads),
            "attempts": attempts, "files": len(files), "elapsed_s": round(elapsed, 4),
        }
        rows.append({**header, "sample_index": len(rows), "success_count": completed,
                     "latency_ms": round(elapsed * 1000, 3), "valid_bytes": valid_bytes,
                     "failure_count": failed, "elapsed_s": round(elapsed, 4),
                     "detail": {"kind": "enqueue" if enqueue else "transfer", **summary}})
        return bh.stream_result(args, rows, {**summary, "metrics": metrics})
    finally:
        probe.cancel_upload_workers(window)
        bh.pump(app, 3.0)
        fx.close_session(app, source, window)
