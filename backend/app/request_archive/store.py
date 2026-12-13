"""模型请求存档的 SQLite 存储。

每次向模型发请求的边界落盘一行：最终消息集、工具清单与摘要水位。与同 Run
上一步请求的公共前缀只存差异（基准行序列号 + 复用长度 + 尾部消息），读取时
按行序完整还原。存档独立成表，不进入 Trace 事件 payload，不拖慢事件流。
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

import aiosqlite

from app.context import ConversationSummaryState
from app.conversation import DEFAULT_DATABASE_PATH
from app.models.types import Message, ToolDefinition

from .models import ModelRequestArchive

_SCHEMA = """
CREATE TABLE IF NOT EXISTS model_request_archives (
    run_id TEXT NOT NULL,
    sequence INTEGER NOT NULL,
    conversation_id TEXT,
    provider TEXT,
    model TEXT,
    prefix_base_sequence INTEGER,
    prefix_message_count INTEGER NOT NULL DEFAULT 0,
    messages_json TEXT NOT NULL,
    tools_json TEXT NOT NULL,
    summary_state_json TEXT,
    max_output_tokens INTEGER,
    created_at TEXT NOT NULL,
    PRIMARY KEY (run_id, sequence)
);

CREATE INDEX IF NOT EXISTS idx_model_request_archives_conversation
ON model_request_archives(conversation_id, run_id, sequence);
"""


class SQLiteRequestArchiveStore:
    """持久化每次模型请求的完整输入，并提供完整还原与级联清理。"""

    def __init__(self, database_path: str | Path = DEFAULT_DATABASE_PATH) -> None:
        self.database_path = Path(database_path).expanduser().resolve()

    async def initialize(self) -> None:
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        async with self._connect() as database:
            await database.executescript(_SCHEMA)
            await database.commit()

    async def record(
        self,
        run_id: str,
        *,
        sequence: int,
        conversation_id: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        messages: Sequence[Message],
        tools: Sequence[ToolDefinition] = (),
        summary_state: ConversationSummaryState | None = None,
        max_output_tokens: int | None = None,
    ) -> ModelRequestArchive:
        """在请求边界落盘一次模型请求；与上一步重复的公共前缀只存差异。

        基准行是同 Run 中 sequence 小于本次的最大行（即"上一步请求"）。
        仅当本次请求完整包含基准行的全部消息（公共前缀 == 基准行长度）时
        才按差异存储；中途改写历史（如压缩重建）则回退为全量快照。
        """

        run_id = _required_identifier(run_id, "run_id")
        if sequence < 1:
            raise ValueError("archive sequence must be at least 1")
        request_messages = tuple(messages)
        if not request_messages:
            raise ValueError("request archive requires at least one message")
        request_tools = tuple(tools)

        async with self._connect() as database:
            await database.execute("BEGIN IMMEDIATE")
            base_row = await _load_row_before(database, run_id, sequence)
            if base_row is None:
                base_messages: tuple[Message, ...] = ()
            else:
                base_messages = await _restore_messages_upto(
                    database,
                    run_id,
                    base_row["sequence"],
                )
            prefix_count = _common_prefix_length(base_messages, request_messages)
            if base_row is not None and prefix_count == len(base_messages):
                base_sequence: int | None = base_row["sequence"]
                stored_messages = request_messages[prefix_count:]
            else:
                base_sequence = None
                prefix_count = 0
                stored_messages = request_messages
            now = datetime.now(UTC).isoformat()
            try:
                await database.execute(
                    """
                    INSERT INTO model_request_archives (
                        run_id, sequence, conversation_id, provider, model,
                        prefix_base_sequence, prefix_message_count,
                        messages_json, tools_json, summary_state_json,
                        max_output_tokens, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        run_id,
                        sequence,
                        _optional_identifier(conversation_id, "conversation_id"),
                        provider,
                        model,
                        base_sequence,
                        prefix_count,
                        _dump_models(stored_messages),
                        _dump_models(request_tools),
                        (
                            summary_state.model_dump_json()
                            if summary_state is not None
                            else None
                        ),
                        max_output_tokens,
                        now,
                    ),
                )
            except aiosqlite.IntegrityError as exc:
                await database.rollback()
                raise ValueError(
                    f"请求存档已存在：run_id={run_id}, sequence={sequence}"
                ) from exc
            await database.commit()
        return ModelRequestArchive(
            run_id=run_id,
            sequence=sequence,
            conversation_id=conversation_id,
            provider=provider,
            model=model,
            messages=request_messages,
            tools=request_tools,
            prefix_base_sequence=base_sequence,
            prefix_message_count=prefix_count,
            stored_messages=stored_messages,
            summary_state=summary_state,
            max_output_tokens=max_output_tokens,
            created_at=datetime.fromisoformat(now),
        )

    async def get(self, run_id: str, sequence: int) -> ModelRequestArchive | None:
        """返回单条存档（已完整还原）。"""

        async with self._connect() as database:
            rows = await _load_rows(database, run_id, upto_sequence=sequence)
        if not rows or rows[-1]["sequence"] != sequence:
            return None
        restored: tuple[Message, ...] = ()
        archive: ModelRequestArchive | None = None
        for row in rows:
            restored = _fold_messages(restored, row)
            archive = _archive_from_row(row, restored)
        return archive

    async def list_for_run(self, run_id: str) -> tuple[ModelRequestArchive, ...]:
        """按 sequence 升序返回该 Run 全部存档（每行完整还原）。"""

        async with self._connect() as database:
            rows = await _load_rows(database, run_id)
        restored: tuple[Message, ...] = ()
        archives: list[ModelRequestArchive] = []
        for row in rows:
            restored = _fold_messages(restored, row)
            archives.append(_archive_from_row(row, restored))
        return tuple(archives)

    async def delete_run(self, run_id: str) -> int:
        """删除整个 Run 的存档，返回删除行数。"""

        run_id = _required_identifier(run_id, "run_id")
        async with self._connect() as database:
            cursor = await database.execute(
                "DELETE FROM model_request_archives WHERE run_id = ?",
                (run_id,),
            )
            await database.commit()
        return cursor.rowcount if cursor.rowcount is not None else 0

    async def delete_conversation(self, conversation_id: str) -> int:
        """删除整个会话全部 Run 的存档，返回删除行数。"""

        conversation_id = _required_identifier(conversation_id, "conversation_id")
        async with self._connect() as database:
            cursor = await database.execute(
                "DELETE FROM model_request_archives WHERE conversation_id = ?",
                (conversation_id,),
            )
            await database.commit()
        return cursor.rowcount if cursor.rowcount is not None else 0

    @asynccontextmanager
    async def _connect(self) -> AsyncIterator[aiosqlite.Connection]:
        database = await aiosqlite.connect(self.database_path)
        database.row_factory = aiosqlite.Row
        try:
            yield database
        finally:
            await database.close()


def _fold_messages(
    previous: tuple[Message, ...],
    row: aiosqlite.Row,
) -> tuple[Message, ...]:
    """按上一行的还原结果折叠当前行，得到本行的完整消息集。"""

    stored = _load_messages(row["messages_json"])
    base_sequence = row["prefix_base_sequence"]
    if base_sequence is None:
        return stored
    prefix_count = row["prefix_message_count"]
    if prefix_count > len(previous):
        raise ValueError(
            "request archive prefix chain is broken: "
            f"run_id={row['run_id']}, sequence={row['sequence']}"
        )
    return (*previous[:prefix_count], *stored)


def _archive_from_row(
    row: aiosqlite.Row,
    restored_messages: tuple[Message, ...],
) -> ModelRequestArchive:
    summary_json = row["summary_state_json"]
    return ModelRequestArchive(
        run_id=row["run_id"],
        sequence=row["sequence"],
        conversation_id=row["conversation_id"],
        provider=row["provider"],
        model=row["model"],
        messages=restored_messages,
        tools=_load_tools(row["tools_json"]),
        prefix_base_sequence=row["prefix_base_sequence"],
        prefix_message_count=row["prefix_message_count"],
        stored_messages=_load_messages(row["messages_json"]),
        summary_state=(
            ConversationSummaryState.model_validate_json(summary_json)
            if summary_json
            else None
        ),
        max_output_tokens=row["max_output_tokens"],
        created_at=datetime.fromisoformat(row["created_at"]),
    )


async def _load_row_before(
    database: aiosqlite.Connection,
    run_id: str,
    sequence: int,
) -> aiosqlite.Row | None:
    cursor = await database.execute(
        """
        SELECT * FROM model_request_archives
        WHERE run_id = ? AND sequence < ?
        ORDER BY sequence DESC
        LIMIT 1
        """,
        (run_id, sequence),
    )
    return await cursor.fetchone()


async def _load_rows(
    database: aiosqlite.Connection,
    run_id: str,
    *,
    upto_sequence: int | None = None,
) -> list[aiosqlite.Row]:
    query = "SELECT * FROM model_request_archives WHERE run_id = ?"
    parameters: list[object] = [run_id]
    if upto_sequence is not None:
        query += " AND sequence <= ?"
        parameters.append(upto_sequence)
    query += " ORDER BY sequence ASC"
    cursor = await database.execute(query, tuple(parameters))
    return list(await cursor.fetchall())


async def _restore_messages_upto(
    database: aiosqlite.Connection,
    run_id: str,
    sequence: int,
) -> tuple[Message, ...]:
    """重放差异链，还原指定行（含）之前的完整消息集。"""

    rows = await _load_rows(database, run_id, upto_sequence=sequence)
    restored: tuple[Message, ...] = ()
    for row in rows:
        restored = _fold_messages(restored, row)
    return restored


def _common_prefix_length(
    left: tuple[Message, ...],
    right: tuple[Message, ...],
) -> int:
    limit = min(len(left), len(right))
    count = 0
    while count < limit and left[count] == right[count]:
        count += 1
    return count


def _dump_models(
    models: Sequence[Message] | Sequence[ToolDefinition],
) -> str:
    return json.dumps(
        [model.model_dump(mode="json") for model in models],
        ensure_ascii=False,
        separators=(",", ":"),
    )


def _load_messages(value: str) -> tuple[Message, ...]:
    return tuple(
        Message.model_validate(item) for item in json.loads(value)
    )


def _load_tools(value: str) -> tuple[ToolDefinition, ...]:
    return tuple(
        ToolDefinition.model_validate(item) for item in json.loads(value)
    )


def _required_identifier(value: str, field_name: str) -> str:
    if not isinstance(value, str):
        raise TypeError(f"{field_name} must be a string")
    normalized = value.strip()
    if not normalized:
        raise ValueError(f"{field_name} cannot be empty")
    return normalized


def _optional_identifier(value: str | None, field_name: str) -> str | None:
    if value is None:
        return None
    return _required_identifier(value, field_name)


__all__ = ["SQLiteRequestArchiveStore"]
