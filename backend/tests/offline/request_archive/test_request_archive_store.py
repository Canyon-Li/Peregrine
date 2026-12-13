"""模型请求存档 store 的差异存储与完整还原测试。"""

from __future__ import annotations

import pytest

from app.context import ConversationSummaryState, RollingConversationSummary
from app.models.types import Message, MessageRole, ToolCall, ToolDefinition
from app.request_archive import (
    ModelRequestArchive,
    SQLiteRequestArchiveStore,
)

_COUNT_TOOL = ToolDefinition(
    name="count",
    description="Count executions",
    parameters={
        "type": "object",
        "properties": {"value": {"type": "integer"}},
        "required": ["value"],
    },
)


def _summary(covered: int, objective: str = "保留当前目标") -> ConversationSummaryState:
    return ConversationSummaryState(
        summary=RollingConversationSummary(current_objective=objective),
        covered_message_count=covered,
    )


@pytest.fixture
async def store(tmp_path) -> SQLiteRequestArchiveStore:
    instance = SQLiteRequestArchiveStore(tmp_path / "peregrine.db")
    await instance.initialize()
    return instance


async def test_store_round_trip_preserves_request_verbatim(
    store: SQLiteRequestArchiveStore,
) -> None:
    messages = (
        Message(role=MessageRole.SYSTEM, content="系统提示"),
        Message(role=MessageRole.USER, content="你好"),
        Message(
            role=MessageRole.ASSISTANT,
            content=None,
            tool_calls=(ToolCall(id="call-1", name="count", arguments={"value": 2}),),
        ),
        Message(
            role=MessageRole.TOOL,
            name="count",
            tool_call_id="call-1",
            content='{"output":"2"}',
        ),
    )

    recorded = await store.record(
        "run-1",
        sequence=1,
        conversation_id="conv-1",
        provider="fake",
        model="fake-model",
        messages=messages,
        tools=(_COUNT_TOOL,),
        summary_state=_summary(covered=1),
        max_output_tokens=512,
    )
    loaded = await store.get("run-1", 1)

    assert isinstance(loaded, ModelRequestArchive)
    assert loaded == recorded
    assert loaded.messages == messages
    assert loaded.tools == (_COUNT_TOOL,)
    assert loaded.summary_state == _summary(covered=1)
    assert loaded.max_output_tokens == 512
    assert loaded.conversation_id == "conv-1"
    assert loaded.provider == "fake"
    assert loaded.model == "fake-model"
    # 首个请求没有基准行，是全量快照。
    assert loaded.prefix_base_sequence is None
    assert loaded.prefix_message_count == 0
    assert loaded.stored_messages == messages


async def test_store_keeps_only_suffix_for_extended_prefix(
    store: SQLiteRequestArchiveStore,
) -> None:
    step_one = (
        Message(role=MessageRole.SYSTEM, content="系统提示"),
        Message(role=MessageRole.USER, content="第一问"),
    )
    assistant = Message(
        role=MessageRole.ASSISTANT,
        content=None,
        tool_calls=(ToolCall(id="call-1", name="count", arguments={"value": 1}),),
    )
    tool_result = Message(
        role=MessageRole.TOOL,
        name="count",
        tool_call_id="call-1",
        content='{"output":"1"}',
    )
    step_two = (*step_one, assistant, tool_result)

    first = await store.record(
        "run-1",
        sequence=1,
        messages=step_one,
        tools=(_COUNT_TOOL,),
    )
    second = await store.record(
        "run-1",
        sequence=2,
        messages=step_two,
        tools=(_COUNT_TOOL,),
    )

    # 公共前缀只存一次：第二行仅落盘新增的尾部消息。
    assert first.stored_messages == step_one
    assert second.prefix_base_sequence == 1
    assert second.prefix_message_count == len(step_one)
    assert second.stored_messages == (assistant, tool_result)
    # 读取时完整还原，与当时实际发出的请求逐字一致。
    assert second.messages == step_two

    archives = await store.list_for_run("run-1")
    assert [archive.messages for archive in archives] == [step_one, step_two]


async def test_store_repeated_request_stores_empty_delta(
    store: SQLiteRequestArchiveStore,
) -> None:
    step_one = (
        Message(role=MessageRole.USER, content="唯一一问"),
    )

    await store.record("run-1", sequence=1, messages=step_one)
    second = await store.record("run-1", sequence=2, messages=step_one)

    assert second.prefix_base_sequence == 1
    assert second.prefix_message_count == 1
    assert second.stored_messages == ()
    assert second.messages == step_one
    assert (await store.list_for_run("run-1"))[-1].messages == step_one


async def test_store_falls_back_to_snapshot_when_history_rewritten(
    store: SQLiteRequestArchiveStore,
) -> None:
    step_one = (
        Message(role=MessageRole.SYSTEM, content="摘要 A"),
        Message(role=MessageRole.USER, content="第一问"),
    )
    # 中间消息被改写（如压缩重建），不再是上一步请求的公共前缀。
    step_two = (
        Message(role=MessageRole.SYSTEM, content="摘要 B"),
        Message(role=MessageRole.USER, content="第一问"),
        Message(role=MessageRole.ASSISTANT, content="回答"),
    )

    await store.record("run-1", sequence=1, messages=step_one)
    second = await store.record("run-1", sequence=2, messages=step_two)

    assert second.prefix_base_sequence is None
    assert second.prefix_message_count == 0
    assert second.stored_messages == step_two
    assert second.messages == step_two


async def test_store_restores_chain_after_reopening_database(
    store: SQLiteRequestArchiveStore,
) -> None:
    step_one = (
        Message(role=MessageRole.SYSTEM, content="系统提示"),
        Message(role=MessageRole.USER, content="第一问"),
    )
    step_two = (
        *step_one,
        Message(role=MessageRole.ASSISTANT, content="第一次回答"),
    )
    step_three = (
        *step_two,
        Message(role=MessageRole.USER, content="第二问"),
    )
    await store.record("run-1", sequence=1, messages=step_one, tools=(_COUNT_TOOL,))
    await store.record("run-1", sequence=2, messages=step_two, tools=(_COUNT_TOOL,))
    await store.record("run-1", sequence=3, messages=step_three)

    reopened = SQLiteRequestArchiveStore(store.database_path)
    await reopened.initialize()

    second = await reopened.get("run-1", 2)
    assert second is not None
    assert second.messages == step_two
    third = await reopened.get("run-1", 3)
    assert third is not None
    assert third.messages == step_three
    assert [archive.messages for archive in await reopened.list_for_run("run-1")] == [
        step_one,
        step_two,
        step_three,
    ]
    # 摘要水位跨进程还原。
    await reopened.record(
        "run-1",
        sequence=4,
        messages=(*step_three, Message(role=MessageRole.ASSISTANT, content="完成")),
        summary_state=_summary(covered=2, objective="新目标"),
    )
    fourth = await reopened.get("run-1", 4)
    assert fourth is not None
    assert fourth.summary_state == _summary(covered=2, objective="新目标")


async def test_store_isolates_runs_and_orders_by_sequence(
    store: SQLiteRequestArchiveStore,
) -> None:
    run_one = (Message(role=MessageRole.USER, content="Run 1"),)
    run_two = (Message(role=MessageRole.USER, content="Run 2"),)
    await store.record("run-1", sequence=1, messages=run_one)
    await store.record("run-2", sequence=1, messages=run_two)
    await store.record("run-1", sequence=2, messages=(*run_one, Message(
        role=MessageRole.ASSISTANT, content="Run 1 完成"
    )))

    run_two_archives = await store.list_for_run("run-2")
    assert len(run_two_archives) == 1
    assert run_two_archives[0].messages == run_two
    assert run_two_archives[0].prefix_base_sequence is None
    # Run 2 的首行不把 Run 1 当作基准。
    assert (await store.list_for_run("run-1"))[0].messages == run_one


async def test_store_deletes_by_run_and_conversation(
    store: SQLiteRequestArchiveStore,
) -> None:
    messages = (Message(role=MessageRole.USER, content="问题"),)
    await store.record(
        "run-1", sequence=1, conversation_id="conv-1", messages=messages
    )
    await store.record(
        "run-1", sequence=2, conversation_id="conv-1", messages=messages
    )
    await store.record(
        "run-2", sequence=1, conversation_id="conv-1", messages=messages
    )
    await store.record(
        "run-3", sequence=1, conversation_id="conv-2", messages=messages
    )

    assert await store.delete_run("run-1") == 2
    assert await store.list_for_run("run-1") == ()
    assert await store.delete_conversation("conv-1") == 1
    assert await store.list_for_run("run-2") == ()
    assert len(await store.list_for_run("run-3")) == 1
    assert await store.delete_conversation("conv-2") == 1
    assert await store.delete_run("missing-run") == 0


async def test_store_rejects_duplicate_sequence_and_empty_messages(
    store: SQLiteRequestArchiveStore,
) -> None:
    messages = (Message(role=MessageRole.USER, content="问题"),)
    await store.record("run-1", sequence=1, messages=messages)

    with pytest.raises(ValueError, match="已存在"):
        await store.record("run-1", sequence=1, messages=messages)
    with pytest.raises(ValueError, match="at least one message"):
        await store.record("run-1", sequence=2, messages=())
    with pytest.raises(ValueError, match="at least 1"):
        await store.record("run-1", sequence=0, messages=messages)
