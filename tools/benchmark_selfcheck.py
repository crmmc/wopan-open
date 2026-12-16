"""Assertions that pin the benchmark's measurement contract.

Run standalone: ``uv run python tools/benchmark_selfcheck.py``;
``benchmark_desktop.py --self-check`` calls :func:`self_check`.
"""

from __future__ import annotations

import json
import math
import re
import tempfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import benchmark_harness as bh
import benchmark_metrics as bm
import benchmark_rounds as rounds
import benchmark_transfer as transfer

_GOOD_METRICS = {"cpu_s": 0.1, "peak_rss_bytes": 1024, "paint_events": 1,
                 "scan_rows": 1, "load_avg": 0.5}


def _payload_checks() -> None:
    """R1: empty/zero-byte/partial child results must never be successes."""
    ok = rounds.payload_ok
    assert ok("first-window", {"painted": True, "latency_ms": 5.0,
                               "metrics": _GOOD_METRICS}) is True
    assert ok("first-window", {"painted": False, "latency_ms": 5.0,
                               "metrics": _GOOD_METRICS}) is False
    assert ok("first-window", {"painted": True, "latency_ms": 0,
                               "metrics": _GOOD_METRICS}) is False
    assert ok("first-window", None) is False
    assert ok("first-window", {"painted": True, "latency_ms": 5.0}) is False
    tenk = {"rows_match": True, "setup_ok": True, "latency_ms": 5.0,
            "metrics": _GOOD_METRICS}
    assert ok("tenk", tenk) is True
    assert ok("tenk", {**tenk, "rows_match": False}) is False
    assert ok("tenk", {**tenk, "setup_ok": False}) is False
    assert ok("tenk", {**tenk, "latency_ms": 0}) is False
    stream = {"streamed": True, "samples": 3, "valid_bytes": 10, "success_count": 1,
              "metrics": _GOOD_METRICS}
    assert ok("transfer-stable", stream, 3) is True
    assert ok("transfer-stable", stream, 0) is False          # empty sample file
    assert ok("transfer-stable", {**stream, "samples": 0}, 3) is False
    assert ok("transfer-stable", {**stream, "valid_bytes": 0, "success_count": 0}, 3) is False
    assert ok("transfer-stable", {**stream, "metrics": {}}, 3) is False
    assert ok("transfer-stable", None) is False


def _sample_file_checks() -> None:
    """R1: an unparseable/empty streamed file yields no samples, never a success."""
    with tempfile.TemporaryDirectory() as tmp:
        empty = Path(tmp) / "empty.jsonl"
        empty.write_text("", encoding="utf-8")
        assert bh.read_jsonl(empty) == []
        assert bh.read_jsonl(Path(tmp) / "missing.jsonl") == []
        good = Path(tmp) / "good.jsonl"
        good.write_text(json.dumps({"sample_index": 0}) + "\n", encoding="utf-8")
        assert bh.read_jsonl(good) == [{"sample_index": 0}]


def _metrics_checks() -> None:
    """R2: exactly one metrics row per round; nulls (not zeros) when unavailable."""
    header = {"round": 1, "scenario": "x", "commit": "c", "platform": "p"}
    block = {"cpu_s": 1.5, "peak_rss_bytes": 99, "paint_events": 7, "scan_rows": 3,
             "load_avg": 0.2}
    row = bm.metric_row(header, 0, block)
    assert row["detail"]["kind"] == "metrics"
    assert bm.round_metrics([row]) == block
    dup = [row, bm.metric_row(header, 1, block)]
    assert bm.round_metrics(dup) == {"metrics_row_count": 2}
    assert bm.round_metrics([]) == {"metrics_row_count": 0}
    missing = bm.round_metrics([bm.metric_row(header, 0, bm.unavailable())])
    assert missing["cpu_s"] is None and missing["metrics_unavailable"] is True
    merged = bm.merge_children([block, block], ["a", "b"])
    assert merged["cpu_s"] == 3.0 and merged["paint_events"] == 14
    assert merged["scan_rows"] == 6 and merged["children_reported"] == 2
    lost = bm.merge_children([block, None], ["a", "b"])
    assert lost["cpu_s"] is None and lost["metrics_unavailable"] is True
    assert lost["unreported"] == ["b"]
    assert lost["load_avg"] is not None, "parent-readable load survives a lost child"


def _timeout_metrics_checks() -> None:
    """S1: a killed tenk child still yields real, non-null metrics with sources."""
    sampler = {"cpu_s": 12.5, "peak_rss_bytes": 300 * 1024 * 1024,
               "samples": 80, "peak_rss_source": "ps-sampled"}
    block = rounds.tenk_timeout_block("sort_name_asc", 20.0, sampler, 0, True)
    assert block["cpu_s"] == 12.5 and block["peak_rss_bytes"] == 300 * 1024 * 1024
    assert block["paint_events"] == 0, "zero paints is real data, not missing data"
    assert block["scan_rows"] == rounds.TENK_ROWS
    assert block["max_pause_ms"] == 20000.0
    assert block["max_pause_is_lower_bound"] is True
    assert block["scan_rows_is_lower_bound"] is True
    assert block["peak_rss_source"] == "ps-sampled"
    assert block["paint_source"] == "child-counter-file"
    assert block["action_completed"] is False
    merged = bm.merge_children([block], ["sort_name_asc"])
    assert merged["cpu_s"] is not None and merged["peak_rss_bytes"] is not None
    assert merged["paint_events"] == 0 and merged["scan_rows"] == rounds.TENK_ROWS
    assert merged["max_pause_ms"] == 20000.0
    assert merged["max_pause_is_lower_bound"] is True
    assert merged["scan_rows_is_lower_bound"] is True
    assert merged["peak_rss_source"] == "ps-sampled"
    assert merged["paint_source"] == "child-counter-file"
    assert "metrics_unavailable" not in merged, "real samples are never marked unavailable"
    with tempfile.TemporaryDirectory() as tmp:
        paints = Path(tmp) / "p.paints"
        assert bh.count_paints(paints) == 0
        paints.write_text("START\npaint\npaint\n", encoding="utf-8")
        assert bh.count_paints(paints) == 2, "only lines after START count"
        paints.write_text("paint\n", encoding="utf-8")
        assert bh.count_paints(paints) == 0, "no START marker means nothing measured"


def _adaptation_checks() -> None:
    """S3: every public product call site used by the tools is declared."""
    used = scan_public_calls(Path(__file__).resolve().parent)
    missing = sorted(used - set(bm.ADAPTATION_POINTS))
    assert not missing, f"undeclared public interfaces: {missing}"
    assert {"transfer_interface", "refresh_current_directory", "update_record",
            "item_table", "search_bar"} <= set(bm.ADAPTATION_POINTS)


def scan_public_calls(tools_dir: Path) -> set[str]:
    """Public attribute names the tools call on window/interface/widget objects.

    Private accesses are skipped: ``benchmark_probe`` owns those by design.
    """
    pattern = re.compile(r"\b(?:window|interface|combo|table|view|spy|backend|service|"
                         r"recycle_interface|file_interface|transfer_interface)\."
                         r"([A-Za-z]\w*)")
    used: set[str] = set()
    for path in sorted(tools_dir.glob("benchmark_*.py")):
        if path.name == "benchmark_probe.py":
            continue
        for name in pattern.findall(path.read_text(encoding="utf-8")):
            if not name.startswith("_"):
                used.add(name)
    return used


def _transfer_checks() -> None:
    """R1/R3: success, failure, pause and unsettled are counted separately."""
    stat = transfer.new_stat()
    stat["start"] = 0.0
    seen: dict[str, str] = {}
    rows = [SimpleNamespace(task_id="a", status="已完成", target_path=None, size=100),
            SimpleNamespace(task_id="b", status="失败", target_path=None, size=50),
            SimpleNamespace(task_id="c", status="已取消", target_path=None, size=70),
            SimpleNamespace(task_id="d", status="已暂停", target_path=None, size=10),
            SimpleNamespace(task_id="e", status="上传中", target_path=None, size=10)]
    transfer.account_results(rows, seen, stat)
    transfer.account_results(rows, seen, stat)  # second pass must not double count
    assert (stat["completed"], stat["failed"], stat["paused"]) == (1, 2, 1)
    assert stat["bytes"] == 100 and stat["unsettled"] == 0
    stat["end"] = 5.0
    assert transfer.direction_elapsed(stat) == 5.0
    assert transfer.new_stat()["start"] is None


def _stats_checks() -> None:
    """R3: direction throughput uses that direction's own bytes and elapsed time."""
    header = {"round": 1, "scenario": "transfer-stable", "commit": "c", "platform": "p"}
    detail = {"kind": "transfer", "download_bytes": 1000, "download_elapsed_s": 2.0,
              "upload_bytes": 500, "upload_elapsed_s": 4.0}
    sample = {**header, "sample_index": 0, "latency_ms": 2000.0, "valid_bytes": 1500,
              "elapsed_s": 4.0, "success_count": 2, "failure_count": 1, "detail": detail}
    beat = {**header, "sample_index": 1, "latency_ms": 20.0, "valid_bytes": 0,
            "elapsed_s": 0.02, "success_count": 0, "failure_count": 0,
            "detail": {"kind": "heartbeat", "overdue_ms": 4.0}}
    stats = bh.scenario_stats([sample, beat])
    assert stats["throughput_download_bytes_per_s"] == 500.0
    assert stats["throughput_upload_bytes_per_s"] == 125.0
    assert stats["heartbeat_sample_count"] == 1
    assert stats["latency_ms"]["max"] is None, "whole-window rows are not action latency"
    assert stats["failure_sample_indexes"] == [0], "failures must not be dropped"
    assert bh.pause_ms({"heartbeat_ms": {"max": 30.0}, "latency_ms": {"max": 900.0}}) == 30.0
    assert bh.pause_ms({"heartbeat_ms": {"max": None}, "latency_ms": {"max": 12.0}}) == 12.0


def self_check() -> None:
    """Assert schema, P95 index rule, throughput formula, and failure retention."""
    keys: dict[str, Any] = {"round_no": 1, "scenario": "self-check", "commit": "local",
                            "platform_name": "x", "latency_ms": 10.0,
                            "valid_bytes": 100, "elapsed_s": 2.0}
    sample = bh.make_sample(sample_index=0, **keys)
    assert not [f for f in bh.SAMPLE_FIELDS if f not in sample], "missing fields"
    for n in (1, 3, 7, 19, 20, 21, 100, 1000):
        values = [float(i) for i in range(n)]
        assert bh.percentile(values, 0.95) == sorted(values)[math.ceil(0.95 * n) - 1]
    samples = [bh.make_sample(sample_index=i, failure_count=int(i == 1), **keys)
               for i in range(3)]
    stats = bh.scenario_stats(samples)
    assert stats["failure_sample_indexes"] == [1], "failures must not be dropped"
    assert stats["failure_count"] == 1 and stats["success_count"] == 3
    assert abs(stats["throughput_bytes_per_s"] - 50.0) < 0.11
    assert bh.over_target("cache-switch", {"latency_ms": {"p95": 101.0}}) is True
    assert bh.over_target("cache-switch", {"latency_ms": {"p95": 99.0}}) is False
    assert bh.over_target("unknown", {}) is None
    _payload_checks()
    _sample_file_checks()
    _metrics_checks()
    _timeout_metrics_checks()
    _stats_checks()
    _transfer_checks()
    _adaptation_checks()
    print("SELF-CHECK PASS: schema, p95 index, direction throughput, failure retention, "
          "targets, payload validation, single metrics row, timeout metrics, "
          "adaptation points")


if __name__ == "__main__":
    self_check()
