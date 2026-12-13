"""重放（replay）执行器：分叉的零副作用受控对比语义。

「重放」与「重来」（restart）泾渭分明（见 .scratch/trace-time-machine/spec.md）。
重放 Run 依然是正常的 Run（有自己的 Trace、用量记账），但工具**一个都不执行**：

- 模型每步收到的输入直接取自源 Run 的请求存档（``ModelRequestArchive``），
  messages / tools / max_output_tokens 与当时实际发出的请求**逐字一致**；
  换模型重放时两个模型拿到相同输入，这是硬约束，不走常规上下文组装；
- 模型发出工具调用时，按“工具名 + 规范化参数”匹配源轨迹（Trace 事件）中的
  已存档结果注入，配对到重放响应自己的 tool_call_id 上；找不到对应记录时
  注入明确的“未沿用”错误结果。任何情况下都不真的执行工具，也不触发审批
  （无执行即无副作用）；
- 存档轨迹走完后模型仍发起工具调用时，重放终止：Run 正常完结
  （COMPLETED / stop_reason=final_answer），最终消息说明“重放走完存档轨迹”。

为什么偏离源轨迹时选择“终止”而不是“降级为正常执行”：重放的核心承诺是
零副作用的受控对比；存档走完后继续执行意味着重新产生真实副作用，而这正是
用户选择重放（而非重来）要避免的。诚实终止并说明，比中途悄悄切换语义更
可预期。想继续探索的用户应改用「重来」分叉。

本执行器不写 Checkpoint、不做上下文压缩、不再落盘请求存档（输入本身就是
源 Run 的存档，重复落盘只会冗余）；因此从重放 Run 再发起「重放」分叉不被
支持（可对源 Run 重放，或从重放 Run「重来」）。
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Sequence
from contextlib import suppress
from dataclasses import dataclass
from typing import Any
from uuid import uuid4

from app.agent.errors import ModelInvocationError
from app.agent.events import (
    AgentEvent,
    AgentEventHandler,
    AgentEventType,
    CompositeEventHandler,
    NullEventHandler,
)
from app.agent.result import (
    AgentError,
    AgentResult,
    AgentStopReason,
    ToolCallRecord,
    ToolRound,
)
from app.models.registry import ModelAdapterRegistry
from app.models.types import (
    AgentMode,
    Message,
    MessageRole,
    ModelRequest,
    ModelUsage,
    ToolCall,
    ToolResult,
    add_model_usage,
)
from app.request_archive.models import ModelRequestArchive

# 存档轨迹走完（源 Run 没有更多存档步）时的终止说明。
_REPLAY_EXHAUSTED_MESSAGE = (
    "重放走完存档轨迹：已按请求存档重放 {steps} 步模型调用"
    "（源 Run 第 {first}..{last} 步），工具结果全部沿用源历史，"
    "未重新执行任何工具。模型在存档轨迹结束后又发起了新的工具调用，"
    "但源 Run 在此之后没有更多存档步，重放到此终止；"
    "如需继续执行（会产生真实副作用），请改用「重来」分叉。"
)

# 重放响应的工具调用在源轨迹中找不到对应记录时的注入结果（不执行工具）。
_UNMATCHED_TOOL_CALL_ERROR = (
    "重放模式：源轨迹中没有与该调用对应的已存档工具结果，结果无法沿用；"
    "重放不执行工具。"
)


@dataclass(frozen=True)
class ReplaySource:
    """一次重放的源材料：请求存档序列与源 Run 的 Trace 事件。

    - ``archives``：从重放起点开始的存档（升序，sequence 为源 Run 的
      1 基步号），每条已被 store 完整还原；
    - ``events``：源 Run 的完整事件集，用于按步号取回源轨迹中每步的
      assistant 消息与工具结果（重放注入用，不重新执行工具）。
    """

    archives: tuple[ModelRequestArchive, ...]
    events: Sequence[AgentEvent]

    def __post_init__(self) -> None:
        if not self.archives:
            raise ValueError("replay source requires at least one archive")


class ReplayAgentRuntime:
    """按请求存档逐字重放模型调用、沿用源轨迹工具结果的执行器。

    与 ``AgentRuntime`` 满足同一执行器接缝（``run_stream``），由
    RunManager 像普通 Runtime 一样启动：Run 生命周期、Trace 注入、血缘与
    写回都复用现有链路，只有“模型输入与工具结果”的来源不同。
    """

    def __init__(
        self,
        model_registry: ModelAdapterRegistry,
        source: ReplaySource,
        *,
        provider: str | None = None,
        model: str | None = None,
    ) -> None:
        self._model_registry = model_registry
        self._source = source
        self._provider = provider
        self._model = model

    async def run_stream(
        self,
        user_input: str,
        *,
        history: Sequence[Message] = (),
        conversation_id: str | None = None,
        event_handler: AgentEventHandler | None = None,
        summary_state: Any | None = None,
        run_id: str | None = None,
        recovery_run_id: str | None = None,
        mode: AgentMode = AgentMode.NORMAL,
    ) -> AsyncIterator[AgentEvent]:
        """以事件流方式执行重放（与 AgentRuntime.run_stream 同接缝）。

        ``summary_state`` 被忽略：重放输入取自存档，存档自带当时的摘要水位。
        """

        queue_handler = _QueueEventHandler()
        handler: AgentEventHandler = queue_handler
        if event_handler is not None:
            handler = CompositeEventHandler(queue_handler, event_handler)

        async def execute() -> None:
            try:
                await self.run(
                    user_input,
                    history=history,
                    conversation_id=conversation_id,
                    event_handler=handler,
                    run_id=run_id,
                )
            finally:
                await queue_handler.finish()

        task = asyncio.create_task(execute())
        try:
            while True:
                item = await queue_handler.next()
                if item is _STREAM_FINISHED:
                    break
                if isinstance(item, AgentEvent):
                    yield item
            await task
        finally:
            if not task.done():
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

    async def run(
        self,
        user_input: str,
        *,
        history: Sequence[Message] = (),
        conversation_id: str | None = None,
        event_handler: AgentEventHandler | None = None,
        run_id: str | None = None,
    ) -> AgentResult:
        """执行重放循环并返回完整结果。"""

        run_id = run_id or uuid4().hex
        emitter = _EventEmitter(
            handler=event_handler or NullEventHandler(),
            run_id=run_id,
            conversation_id=conversation_id,
        )
        # 原始历史保持不变：重放的模型输入来自存档，messages 只用于
        # AgentResult / 会话写回，记录“重放实际走过的轨迹”。
        user_message = Message(role=MessageRole.USER, content=user_input)
        messages: list[Message] = [*history, user_message]
        usage = ModelUsage()
        tool_rounds: list[ToolRound] = []
        tool_calls: list[ToolCallRecord] = []
        steps = 0
        first_source_step = self._source.archives[0].sequence
        last_source_step = self._source.archives[-1].sequence

        try:
            adapter = self._model_registry.get(self._provider)
            resolved_provider = adapter.provider
            resolved_model = self._model or adapter.default_model
        except Exception as exc:
            return await self._finish(
                emitter,
                self._error_result(
                    run_id,
                    messages,
                    ModelInvocationError(f"{type(exc).__name__}: {exc}"),
                    usage=usage,
                ),
            )

        assistant_by_step, results_by_step = _source_trajectory(
            self._source.events
        )

        await emitter.emit(
            AgentEventType.AGENT_STARTED,
            message=messages[-1],
            provider=resolved_provider,
            model=resolved_model,
        )

        for archive in self._source.archives:
            step = steps + 1
            await emitter.emit(
                AgentEventType.MODEL_STARTED,
                step=step,
                provider=resolved_provider,
                model=resolved_model,
            )

            async def emit_text_delta(delta: str) -> None:
                if not delta:
                    return
                await emitter.emit(
                    AgentEventType.MODEL_OUTPUT_DELTA,
                    step=step,
                    provider=resolved_provider,
                    model=resolved_model,
                    delta=delta,
                )

            # 硬约束：请求与存档逐字一致（messages / tools /
            # max_output_tokens 原样照搬）；换模型时只有 request.model
            # 指向覆盖后的模型，其余完全相同。
            request = ModelRequest(
                messages=archive.messages,
                model=resolved_model,
                tools=archive.tools,
                max_output_tokens=archive.max_output_tokens,
            )
            try:
                response = await adapter.complete_stream(
                    request,
                    on_text_delta=emit_text_delta,
                    on_reasoning_delta=None,
                )
            except Exception as exc:
                return await self._finish(
                    emitter,
                    self._error_result(
                        run_id,
                        messages,
                        ModelInvocationError(f"{type(exc).__name__}: {exc}"),
                        usage=usage,
                        steps=steps,
                    ),
                )

            usage = add_model_usage(usage, response.usage)
            steps = step
            assistant_message = response.message.model_copy(
                update={"reasoning": None}
            )
            messages.append(assistant_message)
            await emitter.emit(
                AgentEventType.MODEL_COMPLETED,
                step=step,
                provider=response.provider,
                model=response.model,
                message=assistant_message,
                usage=response.usage,
            )

            tool_calls_in_message = assistant_message.tool_calls
            if not tool_calls_in_message:
                # 模型给出最终回答：重放完成（即使存档还有后续步——
                # 后续步的输入以源轨迹为前提，偏离后继续逐字投喂没有
                # 对比意义，见模块 docstring）。
                return await self._finish(
                    emitter,
                    self._result(
                        run_id=run_id,
                        final_message=assistant_message,
                        messages=messages,
                        steps=steps,
                        stop_reason=AgentStopReason.FINAL_ANSWER,
                        tool_rounds=tool_rounds,
                        tool_calls=tool_calls,
                        usage=usage,
                    ),
                )

            # 模型发出工具调用：从源轨迹取回对应结果注入，绝不执行。
            round_records: list[ToolCallRecord] = []
            consumed: set[str] = set()
            source_assistant = assistant_by_step.get(archive.sequence)
            source_calls = (
                source_assistant.tool_calls if source_assistant else ()
            )
            recorded_results = results_by_step.get(archive.sequence, {})
            for tool_call in tool_calls_in_message:
                result = _injected_tool_result(
                    tool_call,
                    source_calls,
                    recorded_results,
                    consumed,
                )
                record = ToolCallRecord(
                    round_index=len(tool_rounds),
                    tool_call=tool_call,
                    result=result,
                )
                round_records.append(record)
                tool_calls.append(record)
                messages.append(_tool_result_message(result))
                await emitter.emit(
                    AgentEventType.TOOL_COMPLETED,
                    step=step,
                    tool_call=tool_call,
                    tool_result=result,
                )
            tool_rounds.append(
                ToolRound(
                    round_index=len(tool_rounds),
                    assistant_message=assistant_message,
                    records=tuple(round_records),
                )
            )

        # 存档走完时模型仍在发起工具调用：按模块 docstring 的设计决定，
        # 诚实终止并说明（COMPLETED；不降级为会重新执行工具的正常模式）。
        exhausted_message = Message(
            role=MessageRole.ASSISTANT,
            content=_REPLAY_EXHAUSTED_MESSAGE.format(
                steps=steps,
                first=first_source_step,
                last=last_source_step,
            ),
        )
        return await self._finish(
            emitter,
            self._result(
                run_id=run_id,
                final_message=exhausted_message,
                messages=messages,
                steps=steps,
                stop_reason=AgentStopReason.FINAL_ANSWER,
                tool_rounds=tool_rounds,
                tool_calls=tool_calls,
                usage=usage,
            ),
        )

    async def _finish(
        self,
        emitter: _EventEmitter,
        result: AgentResult,
    ) -> AgentResult:
        """发射终态事件（RunManager 从事件的 result 字段取结果）。"""

        await emitter.emit(
            (
                AgentEventType.AGENT_COMPLETED
                if result.ok
                else AgentEventType.AGENT_FAILED
            ),
            step=result.steps or None,
            message=result.final_message,
            usage=result.usage,
            stop_reason=result.stop_reason,
            error=result.error,
            result=result,
        )
        return result

    @staticmethod
    def _result(
        *,
        run_id: str,
        final_message: Message,
        messages: Sequence[Message],
        steps: int,
        stop_reason: AgentStopReason,
        tool_rounds: Sequence[ToolRound],
        tool_calls: Sequence[ToolCallRecord],
        usage: ModelUsage,
    ) -> AgentResult:
        complete_messages = tuple(messages)
        if not complete_messages or complete_messages[-1] != final_message:
            complete_messages = (*complete_messages, final_message)
        return AgentResult(
            run_id=run_id,
            final_message=final_message,
            messages=complete_messages,
            steps=steps,
            stop_reason=stop_reason,
            tool_rounds=tuple(tool_rounds),
            tool_calls=tuple(tool_calls),
            usage=usage,
        )

    @staticmethod
    def _error_result(
        run_id: str,
        messages: Sequence[Message],
        error: ModelInvocationError,
        *,
        usage: ModelUsage,
        steps: int = 0,
    ) -> AgentResult:
        """模型调用失败的失败结果（镜像 AgentRuntime 的错误收口）。"""

        final_message = Message(
            role=MessageRole.ASSISTANT,
            content=f"Agent stopped: {error}",
        )
        return AgentResult(
            run_id=run_id,
            final_message=final_message,
            messages=(*messages, final_message),
            steps=steps,
            stop_reason=AgentStopReason.MODEL_ERROR,
            usage=usage,
            error=AgentError(
                type=type(error).__name__,
                message=str(error),
            ),
        )


def _source_trajectory(
    events: Sequence[AgentEvent],
) -> tuple[dict[int, Message], dict[int, dict[str, ToolResult]]]:
    """按步号索引源轨迹：每步的 assistant 消息与工具结果（by call_id）。"""

    assistant_by_step: dict[int, Message] = {}
    results_by_step: dict[int, dict[str, ToolResult]] = {}
    for event in events:
        if event.step is None:
            continue
        if (
            event.type is AgentEventType.MODEL_COMPLETED
            and event.message is not None
        ):
            assistant_by_step.setdefault(event.step, event.message)
        elif (
            event.type is AgentEventType.TOOL_COMPLETED
            and event.tool_result is not None
        ):
            results_by_step.setdefault(event.step, {})[
                event.tool_result.tool_call_id
            ] = event.tool_result
    return assistant_by_step, results_by_step


def _injected_tool_result(
    tool_call: ToolCall,
    source_calls: Sequence[ToolCall],
    recorded_results: dict[str, ToolResult],
    consumed: set[str],
) -> ToolResult:
    """为重放响应的工具调用取回源轨迹结果（duration_ms=0 表示未执行）。

    按“工具名 + 规范化参数”匹配源 assistant 消息中的工具调用；命中则把
    已存档结果重新配对到重放响应自己的 call_id 上，未命中则注入明确的
    “未沿用”错误结果。绝不执行工具。
    """

    signature = _call_signature(tool_call)
    for source_call in source_calls:
        if source_call.id in consumed:
            continue
        if _call_signature(source_call) != signature:
            continue
        consumed.add(source_call.id)
        recorded = recorded_results.get(source_call.id)
        if recorded is not None:
            return ToolResult(
                tool_call_id=tool_call.id,
                tool_name=recorded.tool_name,
                success=recorded.success,
                output=recorded.output,
                error=recorded.error,
                duration_ms=0,
            )
        break
    return ToolResult(
        tool_call_id=tool_call.id,
        tool_name=tool_call.name,
        success=False,
        error=_UNMATCHED_TOOL_CALL_ERROR,
        duration_ms=0,
    )


def _call_signature(call: ToolCall) -> str:
    """工具调用指纹（与 AgentRuntime 的重复调用检测同规则）。"""

    arguments: Any = call.arguments
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except json.JSONDecodeError:
            return f"{call.name}:{arguments}"
    try:
        canonical = json.dumps(
            arguments,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
            default=str,
        )
    except (TypeError, ValueError):
        canonical = repr(arguments)
    return f"{call.name}:{canonical}"


def _tool_result_message(result: ToolResult) -> Message:
    return Message(
        role=MessageRole.TOOL,
        name=result.tool_name,
        tool_call_id=result.tool_call_id,
        content=result.model_dump_json(exclude_none=True),
    )


class _EventEmitter:
    """为单次重放补充公共标识、顺序并隔离处理器异常。"""

    def __init__(
        self,
        *,
        handler: AgentEventHandler,
        run_id: str,
        conversation_id: str | None,
    ) -> None:
        self._handler = handler
        self._run_id = run_id
        self._conversation_id = conversation_id
        self._sequence = 0

    async def emit(
        self,
        event_type: AgentEventType,
        **payload: Any,
    ) -> None:
        event = AgentEvent(
            run_id=self._run_id,
            conversation_id=self._conversation_id,
            sequence=self._sequence,
            type=event_type,
            **payload,
        )
        self._sequence += 1
        try:
            await self._handler.emit(event)
        except Exception:
            # 事件观察者故障不能中断重放的核心执行流程。
            return


_STREAM_FINISHED = object()


class _QueueEventHandler(AgentEventHandler):
    """把重放回调事件转交给异步迭代器。"""

    def __init__(self) -> None:
        self._queue: asyncio.Queue[AgentEvent | object] = asyncio.Queue(
            maxsize=100
        )

    async def emit(self, event: AgentEvent) -> None:
        await self._queue.put(event)

    async def finish(self) -> None:
        await self._queue.put(_STREAM_FINISHED)

    async def next(self) -> AgentEvent | object:
        return await self._queue.get()


__all__ = ["ReplayAgentRuntime", "ReplaySource"]
