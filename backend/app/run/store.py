"""基于现有 Peregrine SQLite 文件的 Run 生命周期存储。

与 CheckpointStore / TraceStore 共用同一个数据库文件（默认
``backend/.peregrine/peregrine.db``），只新增一张 ``runs`` 表，不引入新的
数据库体系。所有写入使用 ``BEGIN IMMEDIATE`` 原子事务，非法状态转换被拒绝。
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import aiosqlite

from app.conversation import DEFAULT_DATABASE_PATH
from app.models.types import AgentMode

from .models import (
    _ALLOWED_TRANSITIONS,
    TERMINAL_STATUSES,
    Run,
    RunStatus,
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    conversation_id TEXT,
    status TEXT NOT NULL,
    user_message TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    started_at TEXT,
    updated_at TEXT NOT NULL,
    completed_at TEXT,
    error TEXT,
    stop_reason TEXT,
    recovered_from_run_id TEXT,
    forked_from_run_id TEXT,
    fork_event_sequence INTEGER,
    fork_message_boundary INTEGER,
    source TEXT,
    source_id TEXT,
    scheduled_for TEXT,
    triggered_at TEXT,
    mode TEXT NOT NULL DEFAULT 'normal'
);

CREATE INDEX IF NOT EXISTS idx_runs_conversation_updated
ON runs(conversation_id, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_runs_status_updated
ON runs(status, created_at DESC);

CREATE INDEX IF NOT EXISTS idx_runs_fork_parent
ON runs(forked_from_run_id);
"""

# 旧库迁移：为已存在的 runs 表补齐 provenance / fork 列（新库由 _SCHEMA 直接创建）。
_PROVENANCE_COLUMNS = (
    "forked_from_run_id TEXT",
    "fork_event_sequence INTEGER",
    "fork_message_boundary INTEGER",
    "source TEXT",
    "source_id TEXT",
    "scheduled_for TEXT",
    "triggered_at TEXT",
    "mode TEXT NOT NULL DEFAULT 'normal'",
)


class SQLiteRunStore:
    """持久化 Run 生命周期记录，并强制状态转换合法性。"""

    def __init__(self, database_path: str | Path = DEFAULT_DATABASE_PATH) -> None:
        self.database_path = Path(database_path).expanduser().resolve()

    async def initialize(self) -> None:
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        async with self._connect() as database:
            await database.executescript(_SCHEMA)
            for column in _PROVENANCE_COLUMNS:
                try:
                    await database.execute(
                        f"ALTER TABLE runs ADD COLUMN {column}"
                    )
                except aiosqlite.OperationalError:
                    pass  # 列已存在
            await database.commit()

    async def create(
        self,
        *,
        conversation_id: str | None = None,
        user_message: str = "",
        recovered_from_run_id: str | None = None,
        forked_from_run_id: str | None = None,
        fork_event_sequence: int | None = None,
        fork_message_boundary: int | None = None,
        source: str | None = None,
        source_id: str | None = None,
        scheduled_for: datetime | None = None,
        triggered_at: datetime | None = None,
        mode: AgentMode = AgentMode.NORMAL,
    ) -> Run:
        """创建一个 PENDING Run，并返回完整记录。"""

        run_id = uuid4().hex
        now = _now()
        async with self._connect() as database:
            await database.execute("BEGIN IMMEDIATE")
            await database.execute(
                """
                INSERT INTO runs (
                    run_id, conversation_id, status, user_message,
                    created_at, updated_at, recovered_from_run_id,
                    forked_from_run_id, fork_event_sequence,
                    fork_message_boundary,
                    source, source_id, scheduled_for, triggered_at, mode
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    run_id,
                    _optional_identifier(conversation_id),
                    RunStatus.PENDING.value,
                    user_message,
                    now,
                    now,
                    _optional_identifier(recovered_from_run_id),
                    _optional_identifier(forked_from_run_id),
                    _non_negative_int(fork_event_sequence),
                    _non_negative_int(fork_message_boundary),
                    source,
                    _optional_identifier(source_id),
                    (
                        scheduled_for.astimezone(UTC).isoformat()
                        if scheduled_for is not None
                        else None
                    ),
                    (
                        triggered_at.astimezone(UTC).isoformat()
                        if triggered_at is not None
                        else None
                    ),
                    AgentMode(mode).value,
                ),
            )
            await database.commit()
        run = await self.require(run_id)
        return run

    async def get(self, run_id: str) -> Run | None:
        async with self._connect() as database:
            cursor = await database.execute(
                "SELECT * FROM runs WHERE run_id = ?",
                (_required_identifier(run_id, "run_id"),),
            )
            row = await cursor.fetchone()
        return _run_from_row(row) if row is not None else None

    async def list_runs(
        self,
        *,
        conversation_id: str | None = None,
        status: RunStatus | str | None = None,
        forked_from_run_id: str | None = None,
        limit: int = 20,
    ) -> tuple[Run, ...]:
        """按创建时间倒序列出 Run；支持按会话 / 状态 / 分叉父 Run 过滤。

        ``forked_from_run_id`` 用于「某个 Run 的岔路」（分叉 Run 在新会话里，
        不能靠 conversation 过滤找到；见工单 05）。
        """

        if limit < 1:
            raise ValueError("limit must be at least 1")
        clauses: list[str] = []
        parameters: list[object] = []
        if conversation_id is not None:
            clauses.append("conversation_id = ?")
            parameters.append(_required_identifier(conversation_id, "conversation_id"))
        if forked_from_run_id is not None:
            clauses.append("forked_from_run_id = ?")
            parameters.append(
                _required_identifier(forked_from_run_id, "forked_from_run_id")
            )
        if status is not None:
            clauses.append("status = ?")
            parameters.append(RunStatus(status).value)
        query = "SELECT * FROM runs"
        if clauses:
            query += " WHERE " + " AND ".join(clauses)
        query += " ORDER BY created_at DESC LIMIT ?"
        parameters.append(limit)

        async with self._connect() as database:
            cursor = await database.execute(query, tuple(parameters))
            rows = await cursor.fetchall()
        return tuple(_run_from_row(row) for row in rows)

    async def update_status(
        self,
        run_id: str,
        status: RunStatus,
        *,
        error: str | None = None,
        stop_reason: str | None = None,
    ) -> Run:
        """原子状态转换；非法转换抛 ValueError，终态不可再转换。"""

        if not isinstance(status, RunStatus):
            status = RunStatus(status)
        async with self._connect() as database:
            await database.execute("BEGIN IMMEDIATE")
            current = await _require_row(database, run_id)
            allowed = _ALLOWED_TRANSITIONS[current.status]
            if status not in allowed:
                raise ValueError(
                    f"invalid run transition: {current.status.value} -> "
                    f"{status.value}"
                )
            now = _now()
            started_at = (
                current.started_at
                if current.started_at is not None
                else (now if status is RunStatus.RUNNING else None)
            )
            completed_at = (
                now
                if status in TERMINAL_STATUSES
                else None
            )
            await database.execute(
                """
                UPDATE runs
                SET status = ?, started_at = COALESCE(?, started_at),
                    updated_at = ?, completed_at = ?, error = ?, stop_reason = ?
                WHERE run_id = ?
                """,
                (
                    status.value,
                    started_at,
                    now,
                    completed_at,
                    error,
                    stop_reason,
                    run_id,
                ),
            )
            await database.commit()
        return await self.require(run_id)

    async def mark_started(self, run_id: str) -> Run:
        """RUNNING（仅允许 PENDING → RUNNING）。"""

        return await self.update_status(run_id, RunStatus.RUNNING)

    async def mark_completed(
        self,
        run_id: str,
        *,
        stop_reason: str | None = None,
    ) -> Run:
        return await self.update_status(
            run_id,
            RunStatus.COMPLETED,
            stop_reason=stop_reason,
        )

    async def mark_failed(
        self,
        run_id: str,
        *,
        error: str | None = None,
        stop_reason: str | None = None,
    ) -> Run:
        return await self.update_status(
            run_id,
            RunStatus.FAILED,
            error=error,
            stop_reason=stop_reason,
        )

    async def mark_cancelled(
        self,
        run_id: str,
        *,
        error: str | None = None,
    ) -> Run:
        return await self.update_status(
            run_id,
            RunStatus.CANCELLED,
            error=error,
        )

    async def mark_interrupted(
        self,
        run_id: str,
        *,
        error: str | None = None,
    ) -> Run:
        return await self.update_status(
            run_id,
            RunStatus.INTERRUPTED,
            error=error,
        )

    async def require(self, run_id: str) -> Run:
        run = await self.get(run_id)
        if run is None:
            raise KeyError(f"Run 不存在：{run_id}")
        return run

    async def list_ids_for_conversation(
        self,
        conversation_id: str,
    ) -> tuple[str, ...]:
        """返回会话下全部 Run 的 ID（不分页；删除级联清理用）。"""

        async with self._connect() as database:
            cursor = await database.execute(
                "SELECT run_id FROM runs WHERE conversation_id = ?",
                (
                    _required_identifier(
                        conversation_id, "conversation_id"
                    ),
                ),
            )
            rows = await cursor.fetchall()
        return tuple(row["run_id"] for row in rows)

    async def clear_fork_lineage_for_parents(
        self,
        parent_run_ids: Sequence[str],
    ) -> int:
        """清除以指定 Run 为父的分叉血缘（父 Run 被删除时级联调用）。

        子分叉 Run 的三个分叉字段一并置回 NULL，避免指向已删除父 Run 的
        悬空指针。返回被清理的行数。
        """

        unique = list(
            dict.fromkeys(
                _required_identifier(run_id, "run_id")
                for run_id in parent_run_ids
                if run_id and run_id.strip()
            )
        )
        if not unique:
            return 0
        placeholders = ", ".join("?" for _ in unique)
        async with self._connect() as database:
            cursor = await database.execute(
                f"""
                UPDATE runs
                SET forked_from_run_id = NULL,
                    fork_event_sequence = NULL,
                    fork_message_boundary = NULL
                WHERE forked_from_run_id IN ({placeholders})
                """,
                unique,
            )
            await database.commit()
        return cursor.rowcount if cursor.rowcount is not None else 0

    async def delete(self, run_id: str) -> bool:
        """删除 Run 记录，并返回是否实际删除。"""

        async with self._connect() as database:
            cursor = await database.execute(
                "DELETE FROM runs WHERE run_id = ?",
                (_required_identifier(run_id, "run_id"),),
            )
            await database.commit()
        return cursor.rowcount > 0

    @asynccontextmanager
    async def _connect(self) -> AsyncIterator[aiosqlite.Connection]:
        database = await aiosqlite.connect(self.database_path)
        database.row_factory = aiosqlite.Row
        try:
            yield database
        finally:
            await database.close()


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _required_identifier(value: str, field: str) -> str:
    normalized = value.strip()
    if not normalized:
        raise ValueError(f"{field} cannot be empty")
    return normalized


def _optional_identifier(value: str | None) -> str | None:
    if value is None:
        return None
    return _required_identifier(value, "identifier")


def _non_negative_int(value: int | None) -> int | None:
    if value is None:
        return None
    if not isinstance(value, int) or isinstance(value, bool) or value < 0:
        raise ValueError("value must be a non-negative integer")
    return value


async def _require_row(database: aiosqlite.Connection, run_id: str) -> Run:
    cursor = await database.execute(
        "SELECT * FROM runs WHERE run_id = ?",
        (_required_identifier(run_id, "run_id"),),
    )
    row = await cursor.fetchone()
    if row is None:
        raise KeyError(f"Run 不存在：{run_id}")
    return _run_from_row(row)


def _run_from_row(row: aiosqlite.Row) -> Run:
    return Run(
        id=row["run_id"],
        conversation_id=row["conversation_id"],
        status=RunStatus(row["status"]),
        user_message=row["user_message"] or "",
        created_at=_parse_datetime(row["created_at"]),
        started_at=(
            _parse_datetime(row["started_at"])
            if row["started_at"] is not None
            else None
        ),
        updated_at=_parse_datetime(row["updated_at"]),
        completed_at=(
            _parse_datetime(row["completed_at"])
            if row["completed_at"] is not None
            else None
        ),
        error=row["error"],
        stop_reason=row["stop_reason"],
        recovered_from_run_id=row["recovered_from_run_id"],
        forked_from_run_id=(
            row["forked_from_run_id"]
            if "forked_from_run_id" in row.keys()
            else None
        ),
        fork_event_sequence=(
            row["fork_event_sequence"]
            if "fork_event_sequence" in row.keys()
            else None
        ),
        fork_message_boundary=(
            row["fork_message_boundary"]
            if "fork_message_boundary" in row.keys()
            else None
        ),
        source=row["source"] if "source" in row.keys() else None,
        source_id=(
            row["source_id"] if "source_id" in row.keys() else None
        ),
        scheduled_for=(
            _parse_datetime(row["scheduled_for"])
            if "scheduled_for" in row.keys()
            and row["scheduled_for"] is not None
            else None
        ),
        triggered_at=(
            _parse_datetime(row["triggered_at"])
            if "triggered_at" in row.keys()
            and row["triggered_at"] is not None
            else None
        ),
        mode=(
            AgentMode(row["mode"])
            if "mode" in row.keys() and row["mode"] is not None
            else AgentMode.NORMAL
        ),
    )


def _parse_datetime(value: str) -> datetime:
    return datetime.fromisoformat(value)


__all__ = ["SQLiteRunStore"]
