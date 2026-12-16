"""Behavior matrix for the OpenWoPan desktop benchmark (product code untouched).

Each operation runs on its own fresh session, so no row can borrow a previous
operation's status; every row waits for that operation's own terminal state and
carries an explicit PASS/FAIL verdict backed by the fields shown in the table.
Private access is confined to ``benchmark_probe`` (F7/R5).

Run via ``benchmark_desktop.py --scenario behavior-matrix``.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import benchmark_fixtures as fx
import benchmark_harness as bh
import benchmark_matrix_ext as ext
import benchmark_probe as probe
from benchmark_matrix_ext import files as _files
from benchmark_matrix_ext import names as _names
from benchmark_matrix_ext import observe
from benchmark_matrix_ext import uploads as _uploads

from openwopan.auth.session import AuthSession

_M = AuthSession(account_id="bench-account")
Op = Callable[[Path], dict[str, Any]]


@contextmanager
def open_session(work: Path, *, throttle: bool = False) -> Iterator[tuple[Any, Any, Any, Any]]:
    work.mkdir(parents=True, exist_ok=True)
    app, cloud, source, service, window = fx.session(work, throttle=throttle)
    try:
        yield app, cloud, service, window
    finally:
        fx.close_session(app, source, window)


def _op_attach(work: Path) -> dict[str, Any]:
    with open_session(work) as (app, _c, _s, window):
        window.set_auth_session(_M)
        bh.pump(app, 1.0)
        session = window.auth_session()
        return observe(window, app, session is not None,
                       account_id=session.account_id if session else None)


def _op_create(work: Path) -> dict[str, Any]:
    with open_session(work) as (app, _c, _s, window):
        before = _files(window)
        window.create_folder_with_name("NewFolder")
        ok = bh.pump(app, 4, lambda: _files(window) == before + 1)
        return observe(window, app, ok, rows_before=before, rows_after=_files(window))


def _op_duplicate(work: Path) -> dict[str, Any]:
    with open_session(work) as (app, _c, _s, window):
        window.create_folder_with_name("NewFolder")
        bh.pump(app, 4, lambda: "NewFolder" in _names(window))
        window.create_folder_with_name("NewFolder")
        ok = bh.pump(app, 4, lambda: "NewFolder (1)" in _names(window))
        return observe(window, app, ok, names=_names(window))


def _op_rename(work: Path) -> dict[str, Any]:
    with open_session(work) as (app, _c, _s, window):
        names_before = _names(window)
        window.rename_displayed_item(0, "Renamed")
        ok = bh.pump(app, 4, lambda: "Renamed" in _names(window))
        return observe(window, app, ok, names_before=names_before, names_after=_names(window))


def _op_delete(work: Path) -> dict[str, Any]:
    with open_session(work) as (app, _c, _s, window):
        names_before = _names(window)
        window.delete_displayed_items([1])
        ok = bh.pump(app, 4, lambda: _files(window) == len(names_before) - 1)
        return observe(window, app, ok, names_before=names_before, names_after=_names(window))


def _op_move(work: Path) -> dict[str, Any]:
    """R4: after the move, read the *target* directory from the backend."""
    with open_session(work) as (app, _c, service, window):
        names_before = _names(window)
        moved = window.displayed_items()[0].name
        window.move_displayed_items([0], "docs")
        ok = bh.pump(app, 4, lambda: _files(window) == len(names_before) - 1)
        target_names = sorted(item.name for item in service.list_directory("docs"))
        return observe(window, app, ok and moved in target_names,
                       names_before=names_before, names_after=_names(window),
                       moved=moved, target="docs", target_names=target_names)


def _op_search(work: Path) -> dict[str, Any]:
    """R4: the jump must land on directory id 'docs', not merely a path label."""
    with open_session(work) as (app, _c, _s, window):
        window.file_interface.search_bar.setText("report")
        window.request_search()
        view = probe.search_window(window)
        found = bh.pump(app, 6, lambda: view is not None and view.result_table.rowCount() > 0)
        if not found:
            return observe(window, app, False, search_rows=0, target_dir_id="")
        count = view.result_table.rowCount()
        view.jump_requested.emit(("0", "docs"), ("个人云", "Docs"), "doc-1")
        arrived = bh.pump(app, 6, lambda: window.current_directory_id() == "docs")
        return observe(window, app, arrived, search_rows=count,
                       target_dir_id=window.current_directory_id(),
                       path=window.breadcrumb_names()[-1])


def _recycle_rows(window: Any) -> int:
    """R5: rendered recycle rows via the public table widget."""
    return window.recycle_interface.item_table.rowCount()


def _op_recycle(work: Path) -> dict[str, Any]:
    with open_session(work) as (app, _c, _s, window):
        window.refresh_recycle_items()
        ok = bh.pump(app, 5, lambda: _recycle_rows(window) > 0)
        return observe(window, app, ok, recycle_rows=_recycle_rows(window))


def _op_empty(work: Path) -> dict[str, Any]:
    with open_session(work) as (app, _c, _s, window):
        window.refresh_recycle_items()
        bh.pump(app, 5, lambda: _recycle_rows(window) > 0)
        before = _recycle_rows(window)
        window.recycle_interface.empty_requested.emit()
        bh.pump(app, 5, lambda: _recycle_rows(window) == 0)
        after = _recycle_rows(window)
        return observe(window, app, before > 0 and after == 0,
                       recycle_rows_before=before, recycle_rows_after=after)


def _op_restore(work: Path) -> dict[str, Any]:
    with open_session(work) as (app, _c, _s, window):
        window.refresh_recycle_items()
        bh.pump(app, 5, lambda: _recycle_rows(window) > 0)
        window.recycle_interface.item_table.selectRow(0)
        app.processEvents()
        delete_nos = tuple(i.delete_no for i in window.recycle_interface.selected_items())
        window.recycle_interface.restore_requested.emit(delete_nos)
        ok = bh.pump(app, 5, lambda: window.status_message() == "恢复成功，已回到原位置")
        return observe(window, app, ok and bool(delete_nos), delete_nos=list(delete_nos),
                       recycle_rows_after=_recycle_rows(window))


def _op_drop(work: Path) -> dict[str, Any]:
    with open_session(work) as (app, _c, _s, window):
        before = _uploads(window)
        drop = work / "drop.bin"
        drop.write_bytes(b"drop")
        window.handle_upload_drop((drop,))
        ok = bh.pump(app, 8, lambda: _uploads(window) > before)
        return observe(window, app, ok, uploads_before=before, uploads_after=_uploads(window))


def _op_enter(work: Path) -> dict[str, Any]:
    with open_session(work) as (app, _c, _s, window):
        window.file_interface.search_bar.setText("report")
        window.file_interface.search_bar.returnPressed.emit()
        view = probe.search_window(window)
        ok = bh.pump(app, 6, lambda: view is not None and view.result_table.rowCount() > 0)
        return observe(window, app, ok,
                       search_rows=view.result_table.rowCount() if view else 0)


def _op_focus(work: Path) -> dict[str, Any]:
    with open_session(work) as (app, _c, _s, window):
        window.file_interface.file_table.setFocus()
        bh.pump(app, 0.3)
        has_focus = window.file_interface.file_table.hasFocus()
        return observe(window, app, has_focus, has_focus=has_focus)


def _op_empty_filter(work: Path) -> dict[str, Any]:
    with open_session(work) as (app, _c, _s, window):
        rows_before = _files(window)
        combo = window.file_interface.type_filter_combo
        combo.setCurrentText("仅文件夹")
        bh.pump(app, 3, lambda: _files(window) < rows_before)
        rows_when_filtered = _files(window)
        applied = combo.currentText()
        combo.setCurrentText("全部")
        bh.pump(app, 3, lambda: _files(window) == rows_before)
        rows_restored = _files(window)
        ok = rows_when_filtered < rows_before and rows_restored == rows_before
        return observe(window, app, ok, filter_applied=applied,
                       rows_when_filtered=rows_when_filtered,
                       filter_restored=combo.currentText(),
                       rows_restored=rows_restored, rows_before=rows_before)


def _op_refresh(work: Path) -> dict[str, Any]:
    with open_session(work) as (app, cloud, _s, window):
        bh.pump(app, 5, lambda: not probe.directory_busy(window))  # 等初始刷新收尾
        cloud.listing_delay_s = 0.3  # 稳定观察异步“正在加载...”，仅矩阵用
        window.refresh_current_directory(force=True)
        loading = window.status_message() == "正在加载..."
        threaded = probe.directory_busy(window)
        bh.pump(app, 5, lambda: not probe.directory_busy(window))
        cloud.listing_delay_s = 0.0
        return observe(window, app, loading and threaded, loading=loading, threaded=threaded)


def _op_detach(work: Path) -> dict[str, Any]:
    """R4/S2: real logout, then prove the backend reference itself is gone.

    The status is read right after ``refresh_current_directory()`` returns; the
    async cloud-usage reply may overwrite it later ("空间信息已刷新"), so the
    assertion targets the logout transition. ``backend_is_none`` is the direct
    evidence: detach *is* dropping the backend reference.
    """
    with open_session(work) as (app, _c, _s, window):
        bh.pump(app, 3, lambda: not probe.directory_busy(window))  # 等初始刷新收尾
        window.detach_file_browser()
        window.clear_auth_session()
        window.refresh_current_directory()  # no backend: login state, not a request
        status_after_refresh = window.status_message()
        backend_is_none = probe.file_browser(window) is None
        empty = window.displayed_items() == ()
        logged_out = window.auth_session() is None
        backend_detached = backend_is_none and status_after_refresh == "请先登录"
        return observe(window, app, backend_detached and logged_out,
                       backend_is_none=backend_is_none,
                       backend_detached=backend_detached,
                       status_after_refresh=status_after_refresh,
                       displayed_empty=empty, logged_out=logged_out)


MATRIX_OPS: tuple[tuple[str, str, str, Op], ...] = (
    ("登录切换-挂载", "set_auth_session(bench-account)", "auth_session 非空", _op_attach),
    ("新建文件夹", "create_folder_with_name(NewFolder)", "行数 +1", _op_create),
    ("重名处理", "两次 create_folder_with_name(NewFolder)", "出现 NewFolder (1)",
     _op_duplicate),
    ("重命名", "rename_displayed_item(0, Renamed)", "names_after 含 Renamed", _op_rename),
    ("删除", "delete_displayed_items([1])", "names_after 少一项", _op_delete),
    ("移动", "move_displayed_items([0], docs)", "目标目录含被移动项", _op_move),
    ("搜索定位", "search=report → jump docs", "target_dir_id=docs", _op_search),
    ("回收站列表", "refresh_recycle_items()", "回收站行数 >0", _op_recycle),
    ("拖放入队", "handle_upload_drop((drop.bin,))", "uploads_after > before", _op_drop),
    ("清空回收站", "empty_requested.emit()", "回收站行数 before>0 且 after=0", _op_empty),
    ("恢复", "selected delete_no → restore_requested", "状态=恢复成功", _op_restore),
    ("键盘-回车搜索", "search_bar.returnPressed.emit()", "search_rows >0", _op_enter),
    ("焦点-表格", "file_table.setFocus()", "表格 hasFocus", _op_focus),
    ("设置保存重启", "spinbox=12 → 新窗口", "settings.json=12 且新窗口=12", ext.settings_roundtrip),
    ("批量部分失败", "3 文件第 2 个 upload2C 拒绝", "2 完成 + 1 失败(error 非空)",
     ext.batch_partial_failure),
    ("暂停/续传", "节流下载 pause→resume", "状态序列 下载中/已暂停/下载中", ext.pause_resume),
    ("空态-类型筛选", "type_filter=仅文件夹→全部", "筛选生效且可复原", _op_empty_filter),
    ("等待-刷新加载", "refresh_current_directory()", "状态=正在加载...", _op_refresh),
    ("登录切换-解绑", "detach + clear_auth_session", "无 backend、状态=请先登录、无会话",
     _op_detach),
)


def behavior_matrix(cfg: bh.BenchConfig, work_root: Path) -> list[dict[str, Any]]:
    """Run every operation on its own fresh session under ``work_root``."""
    rows: list[dict[str, Any]] = []
    for index, (label, given, expected, op) in enumerate(MATRIX_OPS):
        observed = op(work_root / f"op-{index:02d}")
        passed = bool(observed.pop("passed", False))
        rows.append({"operation": label, "input": given, "expected": expected,
                     "passed": passed, **observed})
    return rows


def behavior_markdown(rows: list[dict[str, Any]]) -> str:
    """Render the 6-column evidence table; 实际 carries every observed field."""
    lines = ["# T01 行为矩阵", "",
             "| 操作 | 输入 | 预期 | 实际（原样） | 判定 | 证据样本号 |",
             "| --- | --- | --- | --- | --- | --- |"]
    structural = {"operation", "input", "expected", "passed"}
    for i, r in enumerate(rows):
        actual = json.dumps({k: v for k, v in r.items() if k not in structural},
                            ensure_ascii=False)
        verdict = "PASS" if r["passed"] else "FAIL"
        lines.append(f"| {r['operation']} | {r['input']} | {r['expected']} | {actual} | "
                     f"{verdict} | behavior-matrix.jsonl#{i + 1} |")
    return "\n".join(lines) + "\n"
