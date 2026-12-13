"""请求存档在 AgentRuntime 请求边界的落盘行为测试。

从尽可能高的接缝（runtime.run 入口）驱动离线假模型，断言存档与当时实际
发送给模型的请求逐字一致；并覆盖前缀复用场景下"差异存储生效、还原完整"。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence

from pydantic import SecretStr

from app.agent.runtime import AgentRuntime
from app.context import (
    ContextBudgetPolicy,
    ContextManager,
    ContextSummarizer,
    ConversationReducer,
    ModelCapabilityRegistry,
    RollingConversationSummary,
    SummaryGenerationResult,
)
from app.models.adapter import ModelAdapter
from app.models.config import ModelSettings, ProviderConfig
from app.models.registry import ModelAdapterRegistry
from app.models.types import (
    ApiStyle,
    Message,
    MessageRole,
    ModelRequest,
    ModelResponse,
    ModelUsage,
    ToolCall,
    ToolDefinition,
)
from app.request_archive import SQLiteRequestArchiveStore
from app.tools.base import BaseTool
from app.tools.registry import ToolRegistry


class FakeModelAdapter(ModelAdapter):
    def __init__(
        self,
        config: ProviderConfig,
        responses: Sequence[ModelResponse | Exception],
    ) -> None:
        super().__init__(config)
        self.responses = list(responses)
        self.requests: list[ModelRequest] = []

    async def complete(self, request: ModelRequest) -> ModelResponse:
        self.requests.append(request)
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    async def close(self) -> None:
        pass


class StreamingFakeModelAdapter(FakeModelAdapter):
    async def complete_stream(
        self,
        request: ModelRequest,
        *,
        on_text_delta: Callable[[str], Awaitable[None]],
        on_reasoning_delta: Callable[[str], Awaitable[None]] | None = None,
    ) -> ModelResponse:
        self.requests.append(request)
        response = self.responses.pop(0)
        assert isinstance(response, ModelResponse)
        return response


class CountingTool(BaseTool):
    definition = ToolDefinition(
        name="count",
        description="Count executions",
        parameters={
            "type": "object",
            "properties": {"value": {"type": "integer"}},
            "required": ["value"],
        },
    )

    def __init__(self) -> None:
        self.executions = 0

    async def execute(self, arguments: dict[str, object]) -> str:
        self.executions += 1
        return str(arguments["value"])


class FixedContextSummarizer(ContextSummarizer):
    """返回固定短摘要，避免离线测试调用真实模型。"""

    async def summarize(
        self,
        previous_summary: RollingConversationSummary | None,
        messages: Sequence[Message],
    ) -> SummaryGenerationResult:
        return SummaryGenerationResult(
            summary=RollingConversationSummary(current_objective="保留当前目标"),
            usage=ModelUsage(input_tokens=7, output_tokens=3, total_tokens=10),
        )


class ExplodingArchiveStore:
    """record 永远失败的存档 store：验证存档故障不影响 Agent 执行。"""

    def __init__(self) -> None:
        self.attempts = 0

    async def record(self, *args: object, **kwargs: object) -> object:
        self.attempts += 1
        raise RuntimeError("archive storage unavailable")


def model_response(
    *,
    content: str | None = None,
    tool_calls: tuple[ToolCall, ...] = (),
) -> ModelResponse:
    return ModelResponse(
        id="fake-response",
        provider="fake",
        model="fake-model",
        message=Message(
            role=MessageRole.ASSISTANT,
            content=content,
            tool_calls=tool_calls,
        ),
        usage=ModelUsage(),
    )


def fake_registry(
    responses: Sequence[ModelResponse | Exception],
) -> tuple[ModelAdapterRegistry, FakeModelAdapter]:
    config = ProviderConfig(
        provider="fake",
        model="fake-model",
        api_key=SecretStr("offline-test-key"),
        api_style=ApiStyle.CHAT_COMPLETIONS,
    )
    adapter = FakeModelAdapter(config, responses)
    registry = ModelAdapterRegistry(ModelSettings(_env_file=None))
    registry.register("fake", lambda _: adapter, config=config)
    return registry, adapter


async def _make_store(tmp_path) -> SQLiteRequestArchiveStore:
    store = SQLiteRequestArchiveStore(tmp_path / "peregrine.db")
    await store.initialize()
    return store


async def test_runtime_archives_every_request_verbatim(tmp_path) -> None:
    """每次模型请求边界落盘，存档内容与实际发出的请求逐字一致。"""

    registry, adapter = fake_registry(
        [
            model_response(
                tool_calls=(
                    ToolCall(id="call-1", name="count", arguments={"value": 1}),
                )
            ),
            model_response(content="最终回答"),
        ]
    )
    tools = ToolRegistry()
    tools.register(CountingTool())
    store = await _make_store(tmp_path)

    result = await AgentRuntime(
        registry,
        tools,
        provider="fake",
        system_prompt="稳定系统提示",
        request_archive_store=store,
    ).run("帮我数到一", conversation_id="conv-1")

    assert result.ok is True
    assert result.steps == 2
    archives = await store.list_for_run(result.run_id)
    assert [archive.sequence for archive in archives] == [1, 2]
    assert len(archives) == len(adapter.requests) == 2
    for archive, request in zip(archives, adapter.requests, strict=True):
        assert archive.run_id == result.run_id
        assert archive.conversation_id == "conv-1"
        assert archive.messages == request.messages
        assert archive.tools == request.tools
        assert archive.max_output_tokens == request.max_output_tokens
        # 逐字一致：消息序列化后也完全相同（含工具协议结构）。
        assert [message.model_dump(mode="json") for message in archive.messages] == [
            message.model_dump(mode="json") for message in request.messages
        ]
    # 无摘要的第一步不虚构水位。
    assert archives[0].summary_state is None


async def test_runtime_archives_summary_watermark(tmp_path) -> None:
    """存档携带与请求对应的滚动摘要水位（原始历史坐标）。"""

    history: list[Message] = []
    for index in range(8):
        history.extend(
            (
                Message(role=MessageRole.USER, content=f"旧问题 {index} " + "问" * 150),
                Message(
                    role=MessageRole.ASSISTANT, content=f"旧回答 {index} " + "答" * 150
                ),
            )
        )
    registry, _adapter = fake_registry([model_response(content="最终回答")])
    capability_registry = ModelCapabilityRegistry()
    capability_registry.register_override(
        "fake",
        "fake-model",
        context_window=2_000,
        max_output_tokens=100,
    )
    context_manager = ContextManager(
        registry=capability_registry,
        budget_policy=ContextBudgetPolicy(safety_margin_tokens=0),
        conversation_reducer=ConversationReducer(
            FixedContextSummarizer(),
            keep_recent_conversation_blocks=2,
            keep_recent_tool_rounds=0,
        ),
    )
    store = await _make_store(tmp_path)

    result = await AgentRuntime(
        registry,
        ToolRegistry(),
        provider="fake",
        system_prompt="稳定系统提示",
        max_output_tokens=100,
        context_manager=context_manager,
        request_archive_store=store,
    ).run("当前问题", history=tuple(history))

    assert result.ok is True
    assert result.summary_state is not None
    archives = await store.list_for_run(result.run_id)
    assert len(archives) == 1
    # 最后一次请求的水位与 Run 结果中的水位一致（同为原始历史坐标）。
    assert archives[-1].summary_state == result.summary_state
    assert archives[-1].messages[0].content == "稳定系统提示"


async def test_runtime_prefix_reuse_stores_only_delta_and_restores_full(
    tmp_path,
) -> None:
    """连续两步大部分相同：第二步只存差异尾部，读取时完整还原。"""

    prompt = "稳定系统提示：按证据回答。"
    history: list[Message] = []
    for index in range(8):
        history.extend(
            (
                Message(role=MessageRole.USER, content=f"旧问题 {index} " + "问" * 150),
                Message(
                    role=MessageRole.ASSISTANT, content=f"旧回答 {index} " + "答" * 150
                ),
            )
        )
    registry, adapter = fake_registry(
        [
            model_response(
                tool_calls=(
                    ToolCall(id="call-1", name="count", arguments={"value": 1}),
                )
            ),
            model_response(content="最终回答"),
        ]
    )
    capability_registry = ModelCapabilityRegistry()
    capability_registry.register_override(
        "fake",
        "fake-model",
        context_window=2_000,
        max_output_tokens=100,
    )
    context_manager = ContextManager(
        registry=capability_registry,
        budget_policy=ContextBudgetPolicy(safety_margin_tokens=0),
        conversation_reducer=ConversationReducer(
            FixedContextSummarizer(),
            keep_recent_conversation_blocks=2,
            keep_recent_tool_rounds=0,
        ),
    )
    tools = ToolRegistry()
    tools.register(CountingTool())
    store = await _make_store(tmp_path)

    result = await AgentRuntime(
        registry,
        tools,
        provider="fake",
        system_prompt=prompt,
        max_output_tokens=100,
        context_manager=context_manager,
        request_archive_store=store,
    ).run("当前问题", history=tuple(history))

    assert result.ok is True
    assert result.steps == 2
    first, second = await store.list_for_run(result.run_id)

    # 第一步全量快照；第二步与上一步公共前缀只存差异。
    assert first.prefix_base_sequence is None
    assert first.stored_messages == first.messages
    assert second.prefix_base_sequence == 1
    assert second.prefix_message_count == len(first.messages)
    assert len(second.stored_messages) < len(second.messages)
    assert len(second.stored_messages) <= 2

    # 还原结果与当时实际发出的请求逐字一致，且第二步确实复用了前缀。
    assert second.messages == adapter.requests[1].messages
    assert second.tools == adapter.requests[1].tools
    assert adapter.requests[1].messages[: len(first.messages)] == first.messages
    assert adapter.requests[1].messages[len(first.messages):] == (
        second.stored_messages
    )
    # 长多步 Run 的存档体积可控：第二步落盘体积远小于第一步全量。
    assert (
        len(second.messages) - len(second.stored_messages) == len(first.messages)
    )


async def test_runtime_survives_archive_store_failure(tmp_path) -> None:
    """存档落盘失败只丢失存档，绝不影响本次模型调用与 Run 结果。"""

    registry, adapter = fake_registry([model_response(content="最终回答")])
    tools = ToolRegistry()
    tools.register(CountingTool())
    failing_store = ExplodingArchiveStore()

    result = await AgentRuntime(
        registry,
        tools,
        provider="fake",
        request_archive_store=failing_store,  # type: ignore[arg-type]
    ).run("请回答")

    assert result.ok is True
    assert result.content == "最终回答"
    assert failing_store.attempts == 1
    assert len(adapter.requests) == 1
