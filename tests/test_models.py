import importlib
from importlib.metadata import PackageNotFoundError, version

import pytest

from openwopan import __version__
from openwopan.tasks.transfer_record import (
    TERMINAL_TRANSFER_STATUSES,
    TransferKey,
    TransferRecord,
)
from openwopan.wopan.models import (
    WopanCloudUsage,
    WopanItem,
    WopanItemKind,
    WopanRecycleItem,
)


def test_package_version_is_available() -> None:
    assert isinstance(__version__, str)


def test_package_version_falls_back_when_distribution_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """importlib.metadata 查不到 openwopan 发行版时，__version__ 应回退为 "0.0.0"。"""
    import openwopan

    def raise_package_not_found(name: str) -> str:
        raise PackageNotFoundError(name)

    monkeypatch.setattr("importlib.metadata.version", raise_package_not_found)
    try:
        module = importlib.reload(openwopan)
        assert module.__version__ == "0.0.0"
    finally:
        monkeypatch.undo()
        importlib.reload(openwopan)

    assert openwopan.__version__ == version("openwopan")


def test_wopan_item_model_uses_openwopan_fields() -> None:
    item = WopanItem(
        item_id="root",
        name="Root",
        kind=WopanItemKind.FOLDER,
        file_type="0",
        download_id="fid-root",
    )

    assert item.item_id == "root"
    assert item.name == "Root"
    assert item.kind is WopanItemKind.FOLDER
    assert item.file_type == "0"
    assert item.download_id == "fid-root"


def test_wopan_item_rejects_negative_size() -> None:
    with pytest.raises(ValueError, match="size must be non-negative"):
        WopanItem(item_id="bad", name="Bad", kind=WopanItemKind.FILE, size=-1)


def test_wopan_item_requires_id_and_name() -> None:
    with pytest.raises(ValueError, match="item_id"):
        WopanItem(item_id="", name="Bad", kind=WopanItemKind.FILE)

    with pytest.raises(ValueError, match="name"):
        WopanItem(item_id="bad", name="", kind=WopanItemKind.FILE)

    with pytest.raises(ValueError, match="download_id"):
        WopanItem(item_id="bad", name="Bad", kind=WopanItemKind.FILE, download_id="")


def test_wopan_cloud_usage_validates_byte_counts() -> None:
    usage = WopanCloudUsage(used_bytes=1024, total_bytes=2048, vip_level="3")

    assert usage.used_bytes == 1024
    assert usage.total_bytes == 2048
    assert usage.vip_level == "3"

    with pytest.raises(ValueError, match="used_bytes"):
        WopanCloudUsage(used_bytes=-1, total_bytes=2048)

    with pytest.raises(ValueError, match="total_bytes"):
        WopanCloudUsage(used_bytes=0, total_bytes=0)


def test_wopan_recycle_item_uses_openwopan_fields() -> None:
    item = WopanRecycleItem(
        delete_no="d-1",
        item_id="item-1",
        name="report.txt",
        kind=WopanItemKind.FILE,
        size=2048,
        keep_days=30,
        file_type="4",
    )

    assert item.delete_no == "d-1"
    assert item.item_id == "item-1"
    assert item.kind is WopanItemKind.FILE
    assert item.size == 2048
    assert item.keep_days == 30
    assert item.file_type == "4"


def test_wopan_recycle_item_requires_delete_no_and_name() -> None:
    with pytest.raises(ValueError, match="delete_no"):
        WopanRecycleItem(delete_no="", item_id="i", name="n", kind=WopanItemKind.FILE)

    with pytest.raises(ValueError, match="name"):
        WopanRecycleItem(delete_no="d", item_id="i", name="", kind=WopanItemKind.FILE)


def test_wopan_recycle_item_rejects_negative_size_and_keep_days() -> None:
    with pytest.raises(ValueError, match="size"):
        WopanRecycleItem(
            delete_no="d", item_id="i", name="n", kind=WopanItemKind.FILE, size=-1
        )

    with pytest.raises(ValueError, match="keep_days"):
        WopanRecycleItem(
            delete_no="d", item_id="i", name="n", kind=WopanItemKind.FILE, keep_days=-1
        )


# ---------------------------------------------------------------------------
# TransferRecord identity, generations and version ordering (AC1)
# ---------------------------------------------------------------------------


def _record(**overrides: object) -> TransferRecord:
    values: dict[str, object] = {
        "task_id": "task-1",
        "direction": "download",
        "name": "file.bin",
        "size": 100,
        "status": "下载中",
        "account_id": "account-a",
    }
    values.update(overrides)
    return TransferRecord(**values)  # type: ignore[arg-type]


def test_transfer_key_isolates_same_task_id_across_accounts_and_directions() -> None:
    base = _record()
    other_account = _record(account_id="account-b")
    other_direction = _record(direction="upload")
    other_task = _record(task_id="task-2")

    keys = {base.key, other_account.key, other_direction.key, other_task.key}

    assert base.key == TransferKey("account-a", "download", "task-1")
    assert len(keys) == 4
    # Same task id across accounts/directions: updating one never touches the other.
    assert base.apply_update(generation=0, version=1, bytes_done=50)
    assert other_account.bytes_done == 0
    assert other_direction.bytes_done == 0


def test_transfer_record_repeated_update_is_idempotent_per_version() -> None:
    record = _record(total_bytes=100)

    assert record.apply_update(generation=0, version=1, bytes_done=40) is True
    assert record.apply_update(generation=0, version=1, bytes_done=99) is False
    assert record.bytes_done == 40
    assert record.version == 1


def test_transfer_record_rejects_version_ordering_regressions() -> None:
    record = _record()
    assert record.apply_update(generation=0, version=2, bytes_done=20)
    assert record.version == 2

    assert record.apply_update(generation=0, version=1, bytes_done=10) is False
    assert record.bytes_done == 20
    # Re-applying the version that is already current leaves the row unchanged.
    assert record.apply_update(generation=0, version=2, bytes_done=30) is False
    assert record.bytes_done == 20


@pytest.mark.parametrize("terminal_status", sorted(TERMINAL_TRANSFER_STATUSES))
def test_transfer_record_terminal_row_rejects_old_generation_and_stale_versions(
    terminal_status: str,
) -> None:
    record = _record(status=terminal_status)
    assert record.is_terminal
    record.version = 5

    # Old generation, even with a higher version, is rejected.
    assert not record.apply_update(generation=-1, version=9, bytes_done=60)
    # Same generation but a non-advancing version is rejected.
    assert not record.apply_update(generation=0, version=5, bytes_done=50)
    assert record.bytes_done == 0
    assert record.version == 5


def test_transfer_record_retry_opens_new_generation_and_accepts_progress() -> None:
    record = _record(status="下载中")
    assert record.apply_update(generation=0, version=1, bytes_done=40)
    record.status = "失败"
    record.error = "网络错误"

    record.start_retry()
    assert (record.generation, record.version, record.error) == (1, 0, "")

    # Stale callback from the closed generation is rejected.
    assert not record.apply_update(generation=0, version=2, bytes_done=80)
    assert record.bytes_done == 40
    # The new execution's progress is accepted.
    assert record.apply_update(generation=1, version=1, bytes_done=10)
    assert record.bytes_done == 10


def test_transfer_record_rejects_partial_ordering_information() -> None:
    record = _record()

    with pytest.raises(ValueError, match="generation and version"):
        record.apply_update(generation=0, bytes_done=1)
    with pytest.raises(ValueError, match="generation and version"):
        record.apply_update(version=1, bytes_done=1)


def test_transfer_record_update_without_ordering_keeps_last_write_wins() -> None:
    record = _record()

    assert record.apply_update(status="已暂停", can_resume=True)
    assert record.status == "已暂停"
    assert record.can_resume is True
    assert record.version == 0


def test_transfer_record_ordered_update_fans_out_every_display_field() -> None:
    record = _record(total_bytes=None, size=None)

    assert record.apply_update(
        generation=0,
        version=1,
        total_bytes=2048,
        active_connections=3,
        max_connections=4,
        can_resume=True,
        error="网络错误",
    )

    assert record.total_bytes == 2048
    assert record.size == 2048  # total doubles as the size source
    assert record.active_connections == 3
    assert record.max_connections == 4
    assert record.can_resume is True
    assert record.error == "网络错误"

    assert record.apply_update(generation=0, version=2, active_connections=-1, max_connections=0)
    assert record.active_connections == 0
    assert record.max_connections == 1


@pytest.mark.parametrize(
    ("status", "bytes_done", "total_bytes", "size", "expected"),
    [
        ("下载中", 0, 100, 100, 0),
        ("下载中", 50, 100, 100, 50),
        ("下载中", 100, 100, 100, 100),
        ("下载中", 150, 100, 100, 100),  # clamped
        ("已完成", 0, None, None, 100),  # terminal completion reads 100%
        ("下载中", 10, None, None, 0),  # no total and no size
        ("下载中", 10, 0, 0, 0),  # zero total never divides
        ("下载中", 10, None, 200, 5),  # falls back to the file size
    ],
)
def test_transfer_record_progress_percent_boundaries(
    status: str,
    bytes_done: int,
    total_bytes: int | None,
    size: int | None,
    expected: int,
) -> None:
    record = _record(status=status, bytes_done=bytes_done, total_bytes=total_bytes, size=size)

    assert record.progress_percent == expected
