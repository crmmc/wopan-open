"""Per-round resource metrics and load-environment capture (F1, F6).

Each round carries exactly one ``detail.kind="metrics"`` row: the parent writes
it from an in-process snapshot, or merges the child payload's metric block for
child scenarios. ``round_metrics`` reads that one row and never sums several.
A child killed on timeout reports nulls plus ``metrics_unavailable`` instead of
zeros. Load isolation records — never enforces — the machine's concurrency.
"""

from __future__ import annotations

import os
import time
from typing import Any

import benchmark_env

METRIC_DEFINITIONS = {
    "cpu_s": "本轮唯一 metrics 行的 CPU 秒：父进程场景为 process_time() 增量，"
             "超时子进程为父进程 ps 采样的累计 CPU 时间；两处都不可得时为 null",
    "peak_rss_bytes": "本轮 RSS 高水位：父进程场景为 ru_maxrss，超时子进程为 ps 采样；"
                      "不可得时为 null（不以 0 冒充）",
    "peak_rss_source": "peak_rss_bytes 的来源：ru_maxrss / ps-sampled",
    "paint_events": "本轮文件表（或传输页 download_table）viewport 收到的 Paint 事件数",
    "paint_source": "paint_events 的来源：进程内计数器 / child-counter-file"
                    "（子进程逐次追加落盘，被 kill 后父进程仍能读到真实次数，0 即真实零绘制）",
    "scan_rows": "本轮实际处理的行数：cache-switch 为 100 次切换各自目标行数之和，"
                 "transfer-center 为 5000，tenk 为动作输入行数 10000",
    "scan_rows_is_lower_bound": "动作未完成时为 true：行数取输入规模，是下界而非实测处理量",
    "max_pause_ms": "本轮 UI 停顿上限：有心跳取心跳最大值，否则取计时动作延迟最大值；"
                    "整段加载耗时（transfer-center load 行）不计入",
    "max_pause_is_lower_bound": "阻塞动作超过测量窗口时为 true：该值是窗口下界，"
                                "真实停顿至少这么长（tenk 超时动作即此情形）",
    "load_avg": "本轮 metrics 行记录时的 1 分钟系统负载（os.getloadavg 首值；不可得为 null）",
    "metrics_unavailable": "子进程指标完全不可得时为 true；此时对应字段为 null，不以 0 冒充",
    "valid_bytes": "有效字节 = 成功校验后的文件字节：下载为每个终态「已完成」的文件大小之和，"
                   "上传为每个返回 code=0000 的文件大小之和（不是服务端写出/请求体字节）",
    "throughput_bytes_per_s": "方向吞吐 = 该方向有效字节 / 该方向实际起止耗时（perf_counter），"
                              "不以固定窗口秒数作分母",
    "adaptation_points": "T11 需核对的公开接口清单（见 ADAPTATION_POINTS），"
                         "全部经 benchmark_probe 或公开属性访问",
}

# Every public product interface the benchmark depends on (S3). self_check scans
# the tool sources and fails when a call site uses something missing here.
ADAPTATION_POINTS = (
    "auth_session",
    "breadcrumb_names",
    "clear_auth_session",
    "create_folder_with_name",
    "current_directory_id",
    "delete_displayed_items",
    "detach_file_browser",
    "directory_busy",
    "displayed_items",
    "download_displayed_item",
    "handle_upload_drop",
    "move_displayed_items",
    "open_tree_path",
    "refresh_current_directory",
    "refresh_recycle_items",
    "rename_displayed_item",
    "request_search",
    "set_auth_session",
    "set_file_browser",
    "status_message",
    "transfer_interface",
    "recycle_interface",
    "file_interface",
    # transfer_interface members
    "add_download_record",
    "download_records",
    "upload_records",
    "pause_download_requested",
    "resume_download_requested",
    "update_record",
    # recycle_interface members
    "item_table",
    "empty_requested",
    "restore_requested",
    "selected_items",
    "render_items",
    "empty_label",
    # file_interface members
    "file_table",
    "type_filter_combo",
    "search_bar",
    "visible_items",
    # window members used by fixtures/children/matrix
    "setting_interface",
    "windowTitle",
    "close",
    "show",
    "resize",
    # backend (service) members
    "list_directory",
    # transfer_interface members beyond the list above
    "batch_updates",
    "download_table",
    # widget members reached through the above
    "viewport",
    "rowCount",
    "count",
    "setCurrentText",
    "currentText",
    "hasFocus",
    "setFocus",
    "selectRow",
    "selectAll",
    "scrollToBottom",
    "horizontalHeader",
    "sectionClicked",
    "setText",
    "text",
    "returnPressed",
    "installEventFilter",
    "result_table",
    "jump_requested",
    # login window (first-window child)
    "current_url",
    "paints",
    "first",
)

METRIC_FIELDS = ("cpu_s", "peak_rss_bytes", "paint_events", "scan_rows", "load_avg")

_RUN_LOAD_START: list[float | None] = [None]


def _load1() -> float | None:
    """Read the 1-minute load average, retrying once (transient OSError)."""
    for attempt in range(2):
        try:
            return os.getloadavg()[0]
        except (OSError, AttributeError):
            if attempt == 0:
                time.sleep(0.05)
    return None


def current_load() -> float | None:
    """Public 1-minute load reading for child metric blocks."""
    return _load1()


def note_run_start() -> None:
    """Capture the load average at run begin (paired with load_avg_end).

    ``load_isolation`` flags ``load_avg_start_unavailable`` when this stayed None.
    """
    _RUN_LOAD_START[0] = _load1()


def load_isolation() -> dict[str, Any]:
    """Record (do not enforce) the machine's concurrency for later noise review."""
    start = _RUN_LOAD_START[0]
    result: dict[str, Any] = {
        "cpu_count": os.cpu_count(),
        "load_avg_start": start,
        "load_avg_end": _load1(),
        "concurrency_note": "单进程泵事件，无并发压测进程；仅记录系统负载，不隔离",
    }
    if start is None:
        # Never silently emit a null: flag it so a reader knows it was unavailable.
        result["load_avg_start_unavailable"] = True
    return result


def snapshot() -> dict[str, Any]:
    """Capture the per-round metric baseline (CPU seconds and current load)."""
    return {"cpu_s": time.process_time(), "load_avg": _load1()}


def delta(before: dict[str, Any], *, paint_events: int, scan_rows: int) -> dict[str, Any]:
    """Finish an in-process round: CPU delta, RSS high-water, paint events, rows."""
    return {
        "cpu_s": round(time.process_time() - before["cpu_s"], 3),
        "peak_rss_bytes": benchmark_env.peak_rss_bytes(),
        "paint_events": int(paint_events),
        "scan_rows": int(scan_rows),
        "load_avg": before.get("load_avg"),
    }


def unavailable() -> dict[str, Any]:
    """Metric block for a child that died before it could report its own numbers."""
    return {"cpu_s": None, "peak_rss_bytes": None, "paint_events": None,
            "scan_rows": None, "metrics_unavailable": True}


def merge_children(blocks: list[dict[str, Any] | None],
                   labels: list[str]) -> dict[str, Any]:
    """One round-level block from per-child reports (one child = one measurement).

    cpu/paint/scan add up across child processes; RSS takes the maximum. A
    metric is null only when some child could not supply it (e.g. ``ps`` never
    answered), never zero standing in for missing data. Lower-bound flags and
    the value sources are carried through so a reader can see which numbers are
    real and which mark an unfinished action.
    """
    reported = [block for block in blocks if block]
    load = next((block.get("load_avg") for block in reported
                 if block.get("load_avg") is not None), None)
    if len(reported) != len(blocks) or not reported:
        result = unavailable()
        result.update({"load_avg": load if load is not None else _load1(),
                       "children_reported": len(reported), "children_total": len(blocks),
                       "unreported": [label for label, block in zip(labels, blocks, strict=True)
                                      if not block]})
        return result

    def total(key: str) -> int | None:
        values = [block.get(key) for block in reported]
        return None if any(v is None for v in values) else sum(int(v) for v in values)

    rss = [block.get("peak_rss_bytes") for block in reported]
    result: dict[str, Any] = {
        "cpu_s": None if any(block.get("cpu_s") is None for block in reported)
        else round(sum(float(block["cpu_s"]) for block in reported), 3),
        "peak_rss_bytes": None if any(v is None for v in rss) else max(int(v) for v in rss),
        "paint_events": total("paint_events"), "scan_rows": total("scan_rows"),
        "load_avg": load if load is not None else _load1(),
        "children_reported": len(reported), "children_total": len(blocks),
        "unreported": [label for label, block in zip(labels, blocks, strict=True)
                       if not block],
    }
    lower_bound = any(block.get("max_pause_is_lower_bound") for block in reported)
    if lower_bound:
        result["max_pause_ms"] = max(float(block.get("max_pause_ms") or 0.0)
                                     for block in reported
                                     if block.get("max_pause_ms") is not None)
        result["max_pause_is_lower_bound"] = True
    if any(block.get("scan_rows_is_lower_bound") for block in reported):
        result["scan_rows_is_lower_bound"] = True
    if any(block.get("metrics_unavailable") for block in reported):
        result["metrics_unavailable"] = True
    for key in ("peak_rss_source", "paint_source"):
        sources = sorted({str(block[key]) for block in reported if block.get(key)})
        if sources:
            result[key] = ",".join(sources)
    timed_out = [block.get("action") for block in reported
                 if block.get("action") and block.get("action_completed") is False]
    if timed_out:
        result["timed_out_children"] = len(timed_out)
        result["timed_out_actions"] = timed_out
    return result


def metric_row(header: dict[str, Any], sample_index: int, block: dict[str, Any],
               extra: dict[str, Any] | None = None) -> dict[str, Any]:
    """Build the round's single ``kind="metrics"`` row from a metric block."""
    values = {key: block.get(key) for key in METRIC_FIELDS}
    values.update({k: v for k, v in block.items() if k not in values})
    return {**header, "sample_index": sample_index, "latency_ms": 0.0, "valid_bytes": 0,
            "elapsed_s": 0.0, "success_count": 0, "failure_count": 0,
            "detail": {"kind": "metrics", **(extra or {}), **values}}


def round_metrics(rows: list[dict[str, Any]]) -> dict[str, Any]:
    """Read the round's single metrics row (never sum several rows)."""
    blocks = [(r.get("detail") or {}) for r in rows
              if (r.get("detail") or {}).get("kind") == "metrics"]
    if len(blocks) != 1:
        return {"metrics_row_count": len(blocks)}
    block = blocks[0]
    result = {key: block.get(key) for key in METRIC_FIELDS}
    for key in ("metrics_unavailable", "max_pause_ms", "max_pause_is_lower_bound",
                "scan_rows_is_lower_bound", "peak_rss_source", "paint_source",
                "children_reported", "children_total", "timed_out_children",
                "timed_out_actions"):
        if block.get(key) is not None:
            result[key] = block[key]
    return result
