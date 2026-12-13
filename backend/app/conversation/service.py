"""ConversationService：统一的 Conversation 输入执行链。

职责：把“一条输入投递到某个 Conversation”完整执行到底，并统一接入 Trace：

    load 最新持久化 history
      → load Conversation Summary
      → RunManager.start()
      → 等待 Run 完成（含 Trace handler 注入）
      → 获取 AgentResult
      → 把完整 Conversation history 写回 ConversationStore
      → 保存最新 Summary
      → 返回 DispatchResult(run, result, trigger)

CLI、Automation、未来 API / Web 都通过它执行，不再各自维护一套
load→start→wait→save 逻辑。本 Service 不包含任何 CLI print/input 逻辑。
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

from app.agent.events import (
    AgentEvent,
    AgentEventHandler,
    AgentEventType,
    CompositeEventHandler,
)
from app.agent.result import AgentResult, AgentStopReason
from app.models.types import AgentMode, Message, MessageRole
from app.request_archive import SQLiteRequestArchiveStore
from app.run.models import TERMINAL_STATUSES, RunStatus
from app.trace import SQLiteTraceEventHandler, SQLiteTraceStore

from .fork import (
    DEFAULT_REPLAY_INSTRUCTION,
    ForkMode,
    plan_fork,
    replay_start_step,
)
from .inputs import ConversationSource, TriggerContext
from .replay import ReplayAgentRuntime, ReplaySource
from .store import SQLiteConversationStore

if TYPE_CHECKING:  # 避免 app.context ↔ app.conversation 循环导入
    from app.context import SQLiteConversationSummaryStore
    from app.run import Run, RunManager

logger = logging.getLogger("peregrine.conversation.service")


@dataclass
class DispatchResult:
    """一次 Conversation 输入投递的完整结果。"""

    run: Run
    result: AgentResult
    trigger: TriggerContext
    conversation_id: str | None


class _NullLock:
    """无会话（conversation_id=None）时使用的空锁：不串行化。"""

    async def __aenter__(self) -> _NullLock:
        return self

    async def __aexit__(self, *exc: object) -> bool:
        return False


_NULL_LOCK = _NullLock()


class ConversationService:
    """统一执行一次 Conversation 输入（手动 / Automation 同路径）。

    同一 conversation 的 dispatch 按会话串行（per-conversation asyncio.Lock），
    避免两个 Run 同时 load history 后互相 replace_messages 导致消息丢失；
    不同 conversation 仍可并行。
    """

    def __init__(
        self,
        conversation_store: SQLiteConversationStore,
        run_manager: RunManager,
        trace_store: SQLiteTraceStore,
        *,
        summary_store: SQLiteConversationSummaryStore | None = None,
        shared_event_handler: AgentEventHandler | None = None,
        request_archive_store: SQLiteRequestArchiveStore | None = None,
        replay_runtime_factory: Callable[
            [str | None, str | None, ReplaySource],
            ReplayAgentRuntime,
        ] | None = None,
    ) -> None:
        self._conversation_store = conversation_store
        self._run_manager = run_manager
        self._trace_store = trace_store
        self._summary_store = summary_store
        # 全局共享观察者（如 Web WebSocket 广播）：始终与 Trace 一起组合，
        # 手动 / Automation 触发的 Run 最终都进入同一条 broadcast path。
        self._shared_event_handler = shared_event_handler
        # 重放分叉（mode="replay"）的依赖：请求存档（源轨迹材料）与重放
        # 执行器工厂（按 provider / model 覆盖构建）。未注入时重放分叉
        # 报错，restart 分叉与常规执行不受影响。
        self._request_archive_store = request_archive_store
        self._replay_runtime_factory = replay_runtime_factory
        self._locks: dict[str, asyncio.Lock] = {}

    def _lock_for(self, conversation_id: str | None) -> Any:
        if conversation_id is None:
            return _NULL_LOCK
        lock = self._locks.get(conversation_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[conversation_id] = lock
        return lock

    async def dispatch(
        self,
        *,
        conversation_id: str | None,
        content: str,
        trigger: TriggerContext | None = None,
        event_handler: AgentEventHandler | None = None,
        on_run_started: Any | None = None,
        mode: AgentMode = AgentMode.NORMAL,
    ) -> DispatchResult:
        """投递一条输入并完整执行（加载最新 → Run → 写回 → Summary）。

        ``event_handler`` 是可选的额外观察者（如 CLI 打印）；Trace 总是由本
        Service 统一注入，Automation 与手动输入走同一条 Trace 路径。

        ``on_run_started`` 可选：Run 创建并拿到 run_id 后、等待完成前被调用
        （``await on_run_started(run_id)``）。Automation 用它立即持久化
        last_run_id —— Run 已启动即记录，崩溃后不会重复补跑。

        ``mode`` 可选：本次执行的模式（NORMAL / PLAN），默认 NORMAL。
        """

        trigger = trigger or TriggerContext(
            source=ConversationSource.MANUAL
        )
        async with self._lock_for(conversation_id):
            return await self._dispatch_locked(
                conversation_id=conversation_id,
                content=content,
                trigger=trigger,
                event_handler=event_handler,
                on_run_started=on_run_started,
                mode=mode,
            )

    async def _dispatch_locked(
        self,
        *,
        conversation_id: str | None,
        content: str,
        trigger: TriggerContext,
        event_handler: AgentEventHandler | None,
        on_run_started: Any | None,
        mode: AgentMode,
    ) -> DispatchResult:
        # 1) 从持久化源加载“触发那一刻最新”的 history / summary。
        history: tuple[Any, ...] = ()
        if conversation_id is not None:
            history = tuple(
                await self._conversation_store.load_messages(conversation_id)
            )
        summary_state = (
            await self._summary_store.load(conversation_id)
            if self._summary_store is not None and conversation_id is not None
            else None
        )

        # 2) 统一注入 Trace handler（+ 全局共享观察者 + 本次额外观察者）。
        trace_handler = SQLiteTraceEventHandler(self._trace_store)
        handlers: list[AgentEventHandler] = [trace_handler]
        if self._shared_event_handler is not None:
            handlers.append(self._shared_event_handler)
        if event_handler is not None:
            handlers.append(event_handler)
        handler: AgentEventHandler = (
            CompositeEventHandler(*handlers)
            if len(handlers) > 1
            else handlers[0]
        )

        # 3) 启动 Run（携带 provenance + mode）并等待完成。
        run_id, _ = await self._run_manager.start(
            content,
            conversation_id=conversation_id,
            history=history,
            summary_state=summary_state,
            event_handler=handler,
            source=trigger.source.value,
            source_id=trigger.automation_id,
            scheduled_for=trigger.scheduled_for,
            triggered_at=trigger.triggered_at,
            mode=mode,
        )
        if on_run_started is not None:
            await on_run_started(run_id)
        try:
            run = await self._run_manager.wait(run_id)
        except KeyboardInterrupt:
            # 用户 Ctrl+C：取消正在执行的 Run（不残留 task），再向上传播。
            try:
                await self._run_manager.cancel(run_id)
            except (ValueError, KeyError):
                pass
            raise
        result = self._run_manager.result(run_id)
        if result is None:
            # 用户取消：runtime 的 CancelledError 直接向上传播，不会产生
            # AgentResult，conversation 因此无法落库 —— 本次 user 消息与中断
            # 内容一并丢失，前端还会一直卡在运行态。这里为取消的 Run 合成
            # 终态结果：落库 user 消息 + 中断说明，并 emit agent_cancelled
            # 让前端进入 cancelled 终态（本轮部分内容不再显示）。
            if run.status is RunStatus.CANCELLED:
                cancelled_message = Message(
                    role=MessageRole.ASSISTANT,
                    content=(
                        "Run cancelled：已停止，未生成最终回复。"
                        "（本轮未完成的内容不会显示）"
                    ),
                )
                result = AgentResult(
                    run_id=run_id,
                    final_message=cancelled_message,
                    messages=(
                        *history,
                        Message(role=MessageRole.USER, content=content),
                        cancelled_message,
                    ),
                    steps=0,
                    stop_reason=AgentStopReason.CANCELLED,
                )
                await handler.emit(
                    AgentEvent(
                        run_id=run_id,
                        conversation_id=conversation_id,
                        sequence=0,
                        type=AgentEventType.AGENT_CANCELLED,
                        message=cancelled_message,
                        stop_reason=AgentStopReason.CANCELLED,
                        result=result,
                    )
                )
            elif run.status is RunStatus.INTERRUPTED:
                # 暂停（中断）：合成 INTERRUPTED 终态结果并 emit agent_failed
                # (stop_reason=interrupted)，前端进入 interrupted 终态并展示
                # “Recover/继续”入口，用户可从 Checkpoint 断点恢复执行。
                interrupted_message = Message(
                    role=MessageRole.ASSISTANT,
                    content=(
                        "Run interrupted：已暂停，可从断点继续。"
                        "（点击 Recover 从保存的中断点恢复）"
                    ),
                )
                result = AgentResult(
                    run_id=run_id,
                    final_message=interrupted_message,
                    messages=(
                        *history,
                        Message(role=MessageRole.USER, content=content),
                        interrupted_message,
                    ),
                    steps=0,
                    stop_reason=AgentStopReason.INTERRUPTED,
                )
                await handler.emit(
                    AgentEvent(
                        run_id=run_id,
                        conversation_id=conversation_id,
                        sequence=0,
                        type=AgentEventType.AGENT_FAILED,
                        message=interrupted_message,
                        stop_reason=AgentStopReason.INTERRUPTED,
                        result=result,
                    )
                )
            else:
                raise RuntimeError("RunManager 未返回最终 AgentResult")

        # 4) 把新的完整 history 写回 ConversationStore（保存最新 Summary）。
        if conversation_id is not None:
            await self._conversation_store.replace_messages(
                conversation_id,
                result.messages,
            )
        if (
            self._summary_store is not None
            and conversation_id is not None
            and result.summary_state is not None
        ):
            await self._summary_store.save(
                conversation_id,
                result.summary_state,
            )

        return DispatchResult(
            run=run,
            result=result,
            trigger=trigger,
            conversation_id=conversation_id,
        )

    async def recover(
        self,
        run_id: str,
        *,
        trigger: TriggerContext | None = None,
        event_handler: AgentEventHandler | None = None,
        on_run_started: Any | None = None,
    ) -> DispatchResult:
        """恢复一个 INTERRUPTED Run，并像 dispatch 一样完整收口。

        CLI 与 RPC 的 recover 都收敛到这里，不再各自维护一条
        load→recover→wait→写回 的链路：

            load 最新持久化 history / summary
            → RunManager.recover()（生命周期只归 RunManager）
            → 等待恢复后的 Run 完成（含 Trace handler 注入）
            → 获取 AgentResult
            → 把最终 messages 写回 ConversationStore
            → 保存最新 Summary
            → 返回 DispatchResult

        recover 语义保持：旧 Run 保持 INTERRUPTED；新 Run 的
        recovered_from_run_id 指向旧 Run（由 RunManager 负责）。
        """

        run = await self._run_manager.get_run(run_id)
        if run is None:
            raise KeyError(f"Run 不存在：{run_id}")
        conversation_id = run.conversation_id
        trigger = trigger or TriggerContext(source=ConversationSource.MANUAL)
        async with self._lock_for(conversation_id):
            return await self._recover_locked(
                run_id=run_id,
                conversation_id=conversation_id,
                trigger=trigger,
                event_handler=event_handler,
                on_run_started=on_run_started,
            )

    async def _recover_locked(
        self,
        *,
        run_id: str,
        conversation_id: str | None,
        trigger: TriggerContext,
        event_handler: AgentEventHandler | None,
        on_run_started: Any | None,
    ) -> DispatchResult:
        # 1) 从持久化源加载最新 history / summary（与 dispatch 一致）。
        history: tuple[Any, ...] = ()
        if conversation_id is not None:
            history = tuple(
                await self._conversation_store.load_messages(conversation_id)
            )
        summary_state = (
            await self._summary_store.load(conversation_id)
            if self._summary_store is not None and conversation_id is not None
            else None
        )

        # 2) 统一注入 Trace handler（+ 全局共享观察者 + 本次额外观察者）。
        trace_handler = SQLiteTraceEventHandler(self._trace_store)
        handlers: list[AgentEventHandler] = [trace_handler]
        if self._shared_event_handler is not None:
            handlers.append(self._shared_event_handler)
        if event_handler is not None:
            handlers.append(event_handler)
        handler: AgentEventHandler = (
            CompositeEventHandler(*handlers)
            if len(handlers) > 1
            else handlers[0]
        )

        # 3) 由 RunManager 启动恢复后的新 Run 并等待完成。
        new_run_id, _ = await self._run_manager.recover(
            run_id,
            history=history,
            summary_state=summary_state,
            event_handler=handler,
        )
        if on_run_started is not None:
            await on_run_started(new_run_id)
        try:
            recovered_run = await self._run_manager.wait(new_run_id)
        except KeyboardInterrupt:
            # 用户 Ctrl+C：取消正在执行的恢复 Run（不残留 task），再向上传播。
            try:
                await self._run_manager.cancel(new_run_id)
            except (ValueError, KeyError):
                pass
            raise
        result = self._run_manager.result(new_run_id)
        if result is None:
            raise RuntimeError("RunManager 未返回最终 AgentResult")

        # 4) 把恢复后的完整 history 写回 ConversationStore（保存最新 Summary）。
        if conversation_id is not None:
            await self._conversation_store.replace_messages(
                conversation_id,
                result.messages,
            )
        if (
            self._summary_store is not None
            and conversation_id is not None
            and result.summary_state is not None
        ):
            await self._summary_store.save(
                conversation_id,
                result.summary_state,
            )

        return DispatchResult(
            run=recovered_run,
            result=result,
            trigger=trigger,
            conversation_id=conversation_id,
        )

    async def is_run_running(self, run_id: str) -> bool:
        """供 Scheduler 做 max_instances 检查（只读 Run 生命周期查询）。"""

        run = await self._run_manager.get_run(run_id)
        return run is not None and run.status.value == "running"

    # ------------------------------------------------------------------
    # fork（时光机：从任意终态 Run 的任意事件点重开一条岔路）
    # ------------------------------------------------------------------

    async def fork(
        self,
        run_id: str,
        *,
        event_sequence: int,
        instruction: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        mode: ForkMode = ForkMode.RESTART,
        trigger: TriggerContext | None = None,
        event_handler: AgentEventHandler | None = None,
        on_run_started: Any | None = None,
    ) -> DispatchResult:
        """从某个终态 Run 的某个 Trace 事件点分叉出新 Run 并完整执行。

        语义（见 .scratch/trace-time-machine/spec.md）：

        - 源会话与源 Run 一个字节都不改；历史截断到分叉点对应的消息边界，
          复制前缀到一个新会话；
        - 边界现场推导一次（Trace 事件 → 消息的映射），并随分叉 Run 持久化
          （``fork_message_boundary``）；
        - 新会话的滚动摘要基于截断后的历史重建：源摘要覆盖的前缀仍落在截断
          范围内时原样沿用（内容不包含“未来”），否则丢弃（不含分叉点之后的
          任何内容，后续由常规摘要链路按需重建）；
        - 新 Run 的用户输入 = 改写指令（若有）> 源 Run 原始输入（分叉点早于
          第一条产物消息时）> 缺省续跑指令；
        - ``provider / model`` 覆盖只对这个 Run 生效（按启动参数解析 Runtime），
          不改全局配置；
        - 工具照常走审批门控：新 Run / 新会话意味着不继承源会话的放行规则；
        - 预算与用量独立入账（Run 天然是独立预算与 Trace 账本单位）；
        - 分叉 Run 记录父 Run + 分叉点（运行库与 Trace 库两侧可查）；
        - 分叉会话自身也记录结构化来源（源自会话 / 源 Run / 分叉点），会话
          列表与详情可据此展示并沿链回溯（嵌套分叉逐级可查）。

        ``mode`` 是重跑语义（泾渭分明的两个选项）：

        - RESTART（默认，「重来」）：从分叉点起工具重新执行，照常走审批；
        - REPLAY（「重放」）：工具结果沿用源历史、一个都不执行，模型每步
          收到的输入取自源 Run 的请求存档（逐字一致，换模型可做零副作用的
          受控对比）。重放不支持 ``instruction`` 改写（会破坏逐字一致）；
          存档轨迹走完而模型仍发起工具调用时，重放 Run 正常完结并在最终
          消息说明“重放走完存档轨迹”（诚实终止，不降级为会重新执行工具的
          正常模式）。详见 ``app.conversation.replay`` 模块 docstring。
        """

        try:
            mode = ForkMode(mode)
        except ValueError as exc:
            raise ValueError(
                f"invalid fork mode: {mode!r} "
                f"(expected one of: {[item.value for item in ForkMode]})"
            ) from exc
        if mode is ForkMode.REPLAY and instruction is not None:
            raise ValueError(
                "replay fork cannot rewrite instructions: replay model "
                "inputs come from request archives verbatim"
            )
        source_run = await self._run_manager.get_run(run_id)
        if source_run is None:
            raise KeyError(f"Run 不存在：{run_id}")
        if source_run.status not in TERMINAL_STATUSES:
            raise ValueError(
                f"only a terminal run can be forked: {run_id} "
                f"({source_run.status.value})"
            )
        source_conversation_id = source_run.conversation_id
        if source_conversation_id is None:
            raise ValueError(
                f"run {run_id} has no conversation history to fork from"
            )
        trigger = trigger or TriggerContext(source=ConversationSource.MANUAL)

        # 与源会话互斥：复制历史期间源会话不能有并发 dispatch 改写历史。
        async with self._lock_for(source_conversation_id):
            return await self._fork_locked(
                source_run=source_run,
                source_conversation_id=source_conversation_id,
                event_sequence=event_sequence,
                instruction=instruction,
                provider=provider,
                model=model,
                mode=mode,
                trigger=trigger,
                event_handler=event_handler,
                on_run_started=on_run_started,
            )

    async def _plan_replay(
        self,
        *,
        source_run: Run,
        source_messages: tuple[Any, ...],
        events: tuple[AgentEvent, ...],
        boundary: int,
        provider: str | None,
        model: str | None,
    ) -> ReplayAgentRuntime:
        """加载源 Run 请求存档并构建重放执行器（重放分叉专用）。

        - 分叉点 → 存档步号的映射现场推导一次：前缀（协议安全边界）内已
          完整落地的步不重放，从第一个不在前缀内的存档步开始；
        - 分叉点之后没有可重放存档步（重放已走完源轨迹）时抛 ``ValueError``，
          由调用方转为 RPC 错误。
        """

        if self._request_archive_store is None:
            raise ValueError(
                "replay fork requires the request archive store"
            )
        if self._replay_runtime_factory is None:
            raise ValueError(
                "replay fork requires a replay runtime factory"
            )
        archives = await self._request_archive_store.list_for_run(
            source_run.id
        )
        if not archives:
            raise ValueError(
                f"run {source_run.id} has no archived model requests to "
                "replay; replay requires the source run to have request "
                "archives"
            )
        start_step = replay_start_step(
            messages=source_messages,
            events=events,
            boundary=boundary,
        )
        if start_step > archives[-1].sequence:
            raise ValueError(
                "nothing to replay after the fork point: the archived "
                f"trajectory of run {source_run.id} ends at step "
                f"{archives[-1].sequence} (replay already walked it)"
            )
        return self._replay_runtime_factory(
            provider,
            model,
            ReplaySource(
                archives=archives[start_step - 1 :],
                events=events,
            ),
        )

    async def _fork_locked(
        self,
        *,
        source_run: Run,
        source_conversation_id: str,
        event_sequence: int,
        instruction: str | None,
        provider: str | None,
        model: str | None,
        mode: ForkMode,
        trigger: TriggerContext,
        event_handler: AgentEventHandler | None,
        on_run_started: Any | None,
    ) -> DispatchResult:
        # 1) 加载源历史 + 源 Run 事件，现场推导分叉点对应的消息边界。
        source_messages = tuple(
            await self._conversation_store.load_messages(source_conversation_id)
        )
        events = await self._trace_store.load_events(source_run.id)
        replay = mode is ForkMode.REPLAY
        plan = plan_fork(
            events=events,
            messages=source_messages,
            fork_event_sequence=event_sequence,
            user_message=source_run.user_message,
            # 重放不改写指令：模型输入必须与存档逐字一致；Run 记录上的
            # 用户输入用重放标注文本（模型看不到它）。
            instruction=None if replay else instruction,
            default_instruction=(
                DEFAULT_REPLAY_INSTRUCTION if replay else None
            ),
        )
        truncated = source_messages[: plan.boundary]

        # 1.5) 重放分叉：先做全部校验并构建重放执行器（校验失败直接报错，
        # 不留下半成品的新会话）。
        replay_runtime: ReplayAgentRuntime | None = None
        if replay:
            replay_runtime = await self._plan_replay(
                source_run=source_run,
                source_messages=source_messages,
                events=events,
                boundary=plan.boundary,
                provider=provider,
                model=model,
            )

        # 2) 新会话摘要：源摘要覆盖的前缀仍在截断范围内则沿用，否则丢弃。
        summary_state = None
        if self._summary_store is not None:
            source_summary = await self._summary_store.load(
                source_conversation_id
            )
            if (
                source_summary is not None
                and source_summary.covered_message_count <= plan.boundary
            ):
                summary_state = source_summary

        # 3) 复制截断后的前缀为新会话（源会话原封不动），并写入结构化分叉
        # 来源：会话列表与详情据此展示“分叉自哪个会话 / 哪次 Run 的哪一步”。
        source_conversation = await self._conversation_store.get(
            source_conversation_id
        )
        title = (
            f"{source_conversation.title}（分叉）"
            if source_conversation is not None
            else "分叉会话"
        )
        fork_conversation = await self._conversation_store.create(
            title=title,
            messages=truncated,
            forked_from_conversation_id=source_conversation_id,
            forked_from_run_id=source_run.id,
            fork_event_sequence=event_sequence,
        )
        # 沿用的摘要立即落库到新会话（内容只覆盖截断范围内的前缀，不含
        # 分叉点之后的信息）；Run 结束后由 result.summary_state 覆盖。
        if self._summary_store is not None and summary_state is not None:
            await self._summary_store.save(fork_conversation.id, summary_state)

        # 新会话的 load → Run → 写回全程持有其会话锁：分叉 Run 执行期间
        # 若有并发 dispatch 指向新会话（如前端拿到广播的 conversation_id），
        # 会被串行化到写回完成之后，避免 replace_messages 互相覆盖。
        # 4) 统一注入 Trace handler（+ 全局共享观察者 + 本次额外观察者）。
        trace_handler = SQLiteTraceEventHandler(self._trace_store)
        handlers: list[AgentEventHandler] = [trace_handler]
        if self._shared_event_handler is not None:
            handlers.append(self._shared_event_handler)
        if event_handler is not None:
            handlers.append(event_handler)
        handler: AgentEventHandler = (
            CompositeEventHandler(*handlers)
            if len(handlers) > 1
            else handlers[0]
        )

        async with self._lock_for(fork_conversation.id):
            # 5) 启动分叉 Run（记录父 Run + 分叉点；provider/model 覆盖只影响
            # 本次执行），并同步 Trace 侧冗余血缘。重放分叉传入重放执行器
            # （输入取自存档、工具不执行）；restart 分叉 runtime=None，由
            # RunManager 按默认 Runtime / 模型覆盖工厂解析，行为不变。
            fork_run_id, _ = await self._run_manager.start(
                plan.user_input,
                conversation_id=fork_conversation.id,
                history=truncated,
                summary_state=summary_state,
                event_handler=handler,
                forked_from_run_id=source_run.id,
                fork_event_sequence=event_sequence,
                fork_message_boundary=plan.boundary,
                provider=provider,
                model=model,
                source=trigger.source.value,
                # 分叉沿用源 Run 的执行模式。
                mode=source_run.mode,
                runtime=replay_runtime,
            )
            try:
                await self._trace_store.set_fork_lineage(
                    fork_run_id,
                    forked_from_run_id=source_run.id,
                    fork_event_sequence=event_sequence,
                    conversation_id=fork_conversation.id,
                )
            except Exception:
                # 运行库是血缘事实源；Trace 侧冗余写失败不阻断分叉。
                logger.warning(
                    "trace fork lineage write failed for run %s",
                    fork_run_id,
                    exc_info=True,
                )
            if on_run_started is not None:
                await on_run_started(fork_run_id)
            try:
                forked_run = await self._run_manager.wait(fork_run_id)
            except KeyboardInterrupt:
                # 用户 Ctrl+C：取消正在执行的分叉 Run（不残留 task），向上传播。
                try:
                    await self._run_manager.cancel(fork_run_id)
                except (ValueError, KeyError):
                    pass
                raise
            result = self._run_manager.result(fork_run_id)
            if result is None:
                raise RuntimeError("RunManager 未返回最终 AgentResult")

            # 6) 把分叉 Run 的完整 history 写回新会话（保存最新 Summary）。
            await self._conversation_store.replace_messages(
                fork_conversation.id,
                result.messages,
            )
            if (
                self._summary_store is not None
                and result.summary_state is not None
            ):
                await self._summary_store.save(
                    fork_conversation.id,
                    result.summary_state,
                )

            return DispatchResult(
                run=forked_run,
                result=result,
                trigger=trigger,
                conversation_id=fork_conversation.id,
            )


__all__ = ["ConversationService", "DispatchResult"]
