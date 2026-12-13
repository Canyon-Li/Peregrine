"""分叉（fork）核心推导：Trace 事件点 → 会话消息边界。

Trace 事件序列与会话消息序列之间没有持久关联；分叉时现场推导一次映射，
把结果（分叉点对应的消息边界）持久化在分叉记录中，不回溯改历史表。

推导规则（见 .scratch/trace-time-machine/spec.md）：

1. **事件归因**：按事件 sequence 升序做单调匹配，把源 Run 的
   ``model_completed``（assistant 消息）与 ``tool_completed``（tool 结果消息）
   事件定位到会话历史中的具体消息位置；
2. **候选边界**：分叉点之前（sequence <= 分叉点）归因到的最后一条消息的
   下一位置；若分叉点早于 Run 的第一条产物消息，则候选边界为源 Run 用户
   输入消息之前（新 Run 原样重发该输入，等价于“这条 Run 从头重跑”）；
3. **协议安全回退**：候选边界若落在工具轮中间（assistant 的 tool_calls
   没有配对的 tool 结果），向前回退到最近的协议完整切点，保证复制进新
   会话的前缀始终满足 tool_calls / 结果配对协议；
4. **新 Run 输入**：显式 ``instruction`` 优先（追加在截断历史之后，即
   “改写 / 追加一句修正”语义）；截断历史不含源 Run 输入时重发原始输入；
   其余情况使用缺省续跑指令。

已知限制（MVP）：Run 未产生任何可归因消息且其输入内容无法在历史中定位
时无法推导边界（抛错）；同一会话中存在多条内容完全相同的用户输入且分叉
目标不是最新 Run 时，锚点可能落到更晚的 Run 段。
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from app.agent.events import AgentEvent, AgentEventType
from app.models.types import Message, MessageRole

# 分叉点之后继续执行时，新 Run 缺省的用户输入（可被 instruction 覆盖）。
DEFAULT_FORK_INSTRUCTION = "从分叉点继续：基于以上历史继续完成原任务。"

# 重放分叉缺省的用户输入（仅用于 Run 记录与结果展示；重放的模型输入来自
# 请求存档，模型看不到这条文本）。
DEFAULT_REPLAY_INSTRUCTION = (
    "重放：从分叉点起沿用源轨迹重新作答（工具结果沿用历史，不重新执行）。"
)


class ForkMode(StrEnum):
    """分叉的重跑语义：泾渭分明的两个选项（spec Implementation Decisions）。

    - RESTART（重来，默认）：从分叉点起工具重新执行，有副作用；
    - REPLAY（重放）：工具结果沿用历史、只让模型重新作答，零副作用的
      受控对比，模型输入取自请求存档（逐字一致）。
    """

    RESTART = "restart"
    REPLAY = "replay"


@dataclass(frozen=True)
class ForkPlan:
    """一次分叉的推导结果。"""

    # 新会话保留源历史的前缀 messages[:boundary]（协议完整切点）。
    boundary: int
    # 源 Run 输入消息在源历史中的下标（判断截断历史是否包含本次输入）。
    run_user_index: int
    # 新 Run 的用户输入。
    user_input: str


def plan_fork(
    *,
    events: Sequence[AgentEvent],
    messages: Sequence[Message],
    fork_event_sequence: int,
    user_message: str,
    instruction: str | None = None,
    default_instruction: str | None = None,
) -> ForkPlan:
    """推导分叉点对应的消息边界与新 Run 输入。

    ``events`` 必须是源 Run 的完整事件集；``messages`` 是源会话的完整持久
    化历史；``user_message`` 是源 Run 的输入（锚点）；``instruction`` 是
    可选的改写指令。``default_instruction`` 覆盖“分叉点之后继续执行”的
    缺省输入文本（重放分叉用它标注语义；不影响改写指令与源输入重发）。
    无法定位边界时抛出 ``ValueError``，由调用方转为 RPC 错误。
    """

    if not messages:
        raise ValueError("source conversation history is empty")
    sequences = {event.sequence for event in events}
    if fork_event_sequence not in sequences:
        raise ValueError(
            f"event sequence {fork_event_sequence} not found in "
            f"run events {sorted(sequences)}"
        )

    attributed = _attribute_messages(events, messages)
    included = [
        index
        for index, sequence in attributed.items()
        if sequence <= fork_event_sequence
    ]
    first_attributed = min(attributed) if attributed else None

    if included:
        boundary = _protocol_safe_boundary(messages, max(included) + 1)
        run_user_index = (
            _last_user_before(messages, first_attributed)
            if first_attributed is not None
            else 0
        )
    else:
        if first_attributed is not None:
            run_user_index = _last_user_before(messages, first_attributed)
        else:
            # Run 未产生任何可归因消息：按输入内容匹配最后一条出现
            # （Run 是该会话最新写入者时即为本次输入）。
            run_user_index = _match_user_content(messages, user_message)
        # 边界停在源 Run 输入之前：新 Run 重发同一条输入（或改写指令）。
        boundary = run_user_index

    if instruction is not None and instruction.strip():
        user_input = instruction
    elif boundary <= run_user_index:
        user_input = user_message
    else:
        user_input = default_instruction or DEFAULT_FORK_INSTRUCTION

    return ForkPlan(
        boundary=boundary,
        run_user_index=run_user_index,
        user_input=user_input,
    )


def replay_start_step(
    *,
    messages: Sequence[Message],
    events: Sequence[AgentEvent],
    boundary: int,
) -> int:
    """推导重放应从请求存档的第几步开始（1 基，存档 sequence 坐标）。

    与「重来」的协议安全边界保持一致：前缀（``messages[:boundary]``）内
    每个已归因消息所属的步，其整轮产物（assistant 消息 + 工具结果）都完整
    落在前缀里（协议安全边界保证 tool_calls / 结果成对），这些步不需要重新
    作答；重放从第一个不在前缀内的存档步开始。分叉点早于一切产物时返回
    1（整条轨迹重放）。

    存档 sequence 与事件 ``step`` 同源（都是 Runtime 主循环的步号），因此
    可直接互相映射。
    """

    attributed = _attribute_messages(events, messages)
    events_by_sequence = {event.sequence: event for event in events}
    completed_steps: set[int] = set()
    for index, sequence in attributed.items():
        event = events_by_sequence.get(sequence)
        if index < boundary and event is not None and event.step is not None:
            completed_steps.add(event.step)
    return max(completed_steps, default=0) + 1


def _attribute_messages(
    events: Sequence[AgentEvent],
    messages: Sequence[Message],
) -> dict[int, int]:
    """把产物事件单调匹配到历史消息位置，返回 {消息位置: 事件 sequence}。"""

    ordered = sorted(events, key=lambda event: event.sequence)
    attributed: dict[int, int] = {}
    cursor = 0
    for event in ordered:
        target = _attribution_target(event)
        if target is None:
            continue
        index = _find_message(messages, target, start=cursor)
        if index is None:
            # 内容漂移等导致的匹配失败：保守跳过（该消息不归因，分叉点
            # 落在它之前，宁可少复制不多复制）。
            continue
        attributed[index] = event.sequence
        cursor = index + 1
    return attributed


def _attribution_target(event: AgentEvent) -> Message | None:
    """返回事件“产出”的那条历史消息（用于定位），无则返回 None。"""

    if event.type is AgentEventType.MODEL_COMPLETED and event.message is not None:
        return event.message
    if (
        event.type is AgentEventType.TOOL_COMPLETED
        and event.tool_result is not None
    ):
        return Message(
            role=MessageRole.TOOL,
            name=event.tool_result.tool_name,
            tool_call_id=event.tool_result.tool_call_id,
        )
    return None


def _find_message(
    messages: Sequence[Message],
    target: Message,
    *,
    start: int,
) -> int | None:
    """从 ``start`` 起查找第一条与 ``target`` 匹配的消息位置。"""

    if target.role is MessageRole.TOOL:
        # tool 结果按 tool_call_id 精确定位。
        call_id = target.tool_call_id
        for index in range(start, len(messages)):
            message = messages[index]
            if message.role is MessageRole.TOOL and message.tool_call_id == call_id:
                return index
        return None
    signature = _message_signature(target)
    for index in range(start, len(messages)):
        if _message_signature(messages[index]) == signature:
            return index
    return None


def _last_user_before(messages: Sequence[Message], index: int) -> int:
    """``index`` 之前（不含）的最后一条 user 消息下标；没有则返回 0。"""

    for position in range(index - 1, -1, -1):
        if messages[position].role is MessageRole.USER:
            return position
    return 0


def _match_user_content(messages: Sequence[Message], user_message: str) -> int:
    """按内容匹配源 Run 输入的最后一条出现；无法定位时抛 ValueError。"""

    for index in range(len(messages) - 1, -1, -1):
        message = messages[index]
        if (
            message.role is MessageRole.USER
            and (message.content or "") == user_message
        ):
            return index
    raise ValueError(
        "cannot locate the run input in conversation history; "
        "the run produced no attributable messages"
    )


def _protocol_safe_boundary(messages: Sequence[Message], boundary: int) -> int:
    """把边界向前回退到最近的协议完整切点（tool_calls / 结果配对完整）。"""

    calls_in_prefix = {
        call.id
        for message in messages[:boundary]
        if message.role is MessageRole.ASSISTANT
        for call in message.tool_calls
    }
    results_in_prefix = {
        message.tool_call_id
        for message in messages[:boundary]
        if message.role is MessageRole.TOOL
    }
    while boundary > 0 and (calls_in_prefix != results_in_prefix):
        dropped = messages[boundary - 1]
        if dropped.role is MessageRole.ASSISTANT:
            calls_in_prefix -= {call.id for call in dropped.tool_calls}
        elif dropped.role is MessageRole.TOOL:
            results_in_prefix.discard(dropped.tool_call_id)
        boundary -= 1
    return boundary


def _message_signature(message: Message) -> tuple[Any, ...]:
    return (
        message.role.value,
        message.content or "",
        message.name,
        message.tool_call_id,
        tuple(
            (call.id, call.name, _arguments_key(call.arguments))
            for call in message.tool_calls
        ),
    )


def _arguments_key(arguments: dict[str, Any] | str) -> str:
    if isinstance(arguments, str):
        return arguments
    try:
        return json.dumps(arguments, ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        return repr(arguments)


__all__ = [
    "DEFAULT_FORK_INSTRUCTION",
    "DEFAULT_REPLAY_INSTRUCTION",
    "ForkMode",
    "ForkPlan",
    "plan_fork",
    "replay_start_step",
]
