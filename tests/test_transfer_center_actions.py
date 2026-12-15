"""Transfer batch-delete prompts kept intact by the T07 widget split."""

from __future__ import annotations

from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

import openwopan.ui.transfer_actions as actions_module
from openwopan.tasks.transfer_record import TransferRecord
from openwopan.ui.main_window import TransferInterface


def _download(task_id: str, status: str) -> TransferRecord:
    return TransferRecord(
        task_id=task_id,
        direction="download",
        name=f"{task_id}.bin",
        size=10,
        target_path=Path(f"/tmp/{task_id}.bin"),
        status=status,
    )


def test_download_delete_warns_when_selection_has_no_deletable_rows(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch
) -> None:
    warnings: list[dict[str, object]] = []

    class _InfoBar:
        @staticmethod
        def warning(**kwargs: object) -> None:
            warnings.append(kwargs)

    monkeypatch.setattr(actions_module, "InfoBar", _InfoBar)
    transfer = TransferInterface()
    removed: list[object] = []
    transfer.remove_records_requested.connect(lambda *args: removed.append(args))
    transfer.add_download_record(_download("active", "下载中"))
    transfer.download_table.selectRow(0)

    transfer._request_delete_selected("download")

    assert removed == []
    assert warnings and warnings[0]["title"] == "删除下载任务"
    assert "没有可删除的任务" in str(warnings[0]["content"])


@pytest.mark.parametrize("accepted", [True, False])
def test_batch_delete_over_five_rows_requires_confirmation(
    qapp: QApplication, monkeypatch: pytest.MonkeyPatch, accepted: bool
) -> None:
    dialogs: list[object] = []

    class _MessageBox:
        def __init__(self, title: str, content: str, parent: object) -> None:
            self.title = title
            self.content = content
            dialogs.append(self)

        def exec(self) -> bool:
            return accepted

    monkeypatch.setattr(actions_module, "MessageBox", _MessageBox)
    transfer = TransferInterface()
    removed: list[tuple[str, set[str]]] = []
    transfer.remove_records_requested.connect(
        lambda direction, ids: removed.append((direction, set(ids)))
    )
    for index in range(6):
        transfer.add_upload_record(
            TransferRecord(
                task_id=f"t-{index}",
                direction="upload",
                name=f"{index}.bin",
                size=10,
                status="已完成",
            )
        )
    transfer.upload_table.selectAll()

    transfer._request_delete_selected("upload")

    assert dialogs and dialogs[0].title == "确认删除"
    assert removed == ([("upload", {f"t-{index}" for index in range(6)})] if accepted else [])
