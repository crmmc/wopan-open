"""Ordered batch execution for transfer-history rows in one transaction.

Split out of ``transfer_records`` so both modules stay within the size budget;
the SQL text itself still lives in ``transfer_records`` (the store owner). The
executor commits once at the end of a batch and rolls the whole batch back on
any failure, so a failed batch leaves the previous committed rows readable and
never reports a half-applied success.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass

from openwopan.storage.transfer_records import (
    _SQL_DELETE,
    _SQL_UPDATE_PROGRESS,
    _SQL_UPSERT,
    TransferRecordRow,
    _require_direction,
    _row_parameters,
)


@dataclass(frozen=True, slots=True)
class BatchUpsert:
    """Insert-or-replace one full history row inside a batch."""

    row: TransferRecordRow


@dataclass(frozen=True, slots=True)
class BatchProgress:
    """Update progress-only columns of one existing row (never inserts)."""

    direction: str
    task_id: str
    bytes_done: int
    active_connections: int
    updated_at: float


@dataclass(frozen=True, slots=True)
class BatchDelete:
    """Delete one direction's rows by task id."""

    direction: str
    task_ids: tuple[str, ...]


TransferRecordOperation = BatchUpsert | BatchProgress | BatchDelete


def apply_operations(
    connection: sqlite3.Connection, operations: Sequence[TransferRecordOperation]
) -> int:
    """Execute ordered operations and commit once; roll everything back on failure.

    Returns the number of executed operations. Progress updates without a task
    id and deletes without ids are skipped and not counted, mirroring the
    single-operation store methods.
    """
    applied = 0
    try:
        for operation in operations:
            if isinstance(operation, BatchUpsert):
                _require_direction(operation.row.direction)
                connection.execute(_SQL_UPSERT, _row_parameters(operation.row))
            elif isinstance(operation, BatchProgress):
                if not operation.task_id:
                    continue
                _require_direction(operation.direction)
                connection.execute(
                    _SQL_UPDATE_PROGRESS,
                    (
                        operation.bytes_done,
                        operation.active_connections,
                        operation.updated_at,
                        operation.direction,
                        operation.task_id,
                    ),
                )
            else:
                _require_direction(operation.direction)
                ids = [task_id for task_id in operation.task_ids if task_id]
                if not ids:
                    continue
                connection.executemany(
                    _SQL_DELETE, [(operation.direction, task_id) for task_id in ids]
                )
            applied += 1
        connection.commit()
    except BaseException:
        connection.rollback()
        raise
    return applied
