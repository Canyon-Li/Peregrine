"""run RPC methods。

run.recover 保持现有语义：旧 Run 保持 INTERRUPTED，创建新 Run，
``new_run.recovered_from_run_id = old_run.id``。不修改 Checkpoint recovery 协议。
run.fork 从任意终态 Run 的任意事件点重开一条岔路（新会话 + 新 Run），
完整执行链由 ConversationService.fork 收口，与 dispatch / recover 同路径；
``mode`` 参数区分「重来」（restart，默认，工具重新执行）与「重放」
（replay，工具结果沿用历史、模型输入取自请求存档，零副作用）。
run.delete 删除一个终态 Run，并级联清理请求存档与相关分叉血缘。
"""

from __future__ import annotations

from typing import Any

from app.conversation.fork import ForkMode
from app.models.errors import UnsupportedProviderError
from app.run import TERMINAL_STATUSES, RunStatus

from ..dispatcher import RpcContext, RpcDispatcher
from ..protocol import (
    INVALID_STATE,
    RESOURCE_NOT_FOUND,
    JsonRpcError,
    RpcErrorCode,
)


async def run_list(params: dict[str, Any], ctx: RpcContext) -> dict[str, Any]:
    conversation_id = params.get("conversation_id")
    if conversation_id is not None and not isinstance(conversation_id, str):
        raise JsonRpcError(
            RpcErrorCode.INVALID_PARAMS,
            "conversation_id must be a string",
        )
    # 按分叉父 Run 过滤：找「某个 Run 的岔路」（分叉 Run 挂在新会话里，
    # conversation 过滤够不着；工单 05 的时间线标记与双栏对比靠它取数）。
    forked_from_run_id = params.get("forked_from_run_id")
    if forked_from_run_id is not None and not isinstance(forked_from_run_id, str):
        raise JsonRpcError(
            RpcErrorCode.INVALID_PARAMS,
            "forked_from_run_id must be a string",
        )
    status = params.get("status")
    if status is not None:
        try:
            status = RunStatus(status)
        except ValueError as exc:
            raise JsonRpcError(
                RpcErrorCode.INVALID_PARAMS,
                f"invalid status: {status}",
            ) from exc
    limit = _positive_int(params, "limit", default=50)
    runs = await ctx.application.run_manager.list_runs(
        conversation_id=conversation_id,
        status=status,
        forked_from_run_id=forked_from_run_id,
        limit=limit,
    )
    return {"runs": runs, "count": len(runs)}


async def run_get(params: dict[str, Any], ctx: RpcContext) -> dict[str, Any]:
    run_id = _require_str(params, "run_id")
    run = await ctx.application.run_manager.get_run(run_id)
    if run is None:
        raise JsonRpcError(RESOURCE_NOT_FOUND, "run not found")
    return {"run": run}


async def run_cancel(params: dict[str, Any], ctx: RpcContext) -> dict[str, Any]:
    run_id = _require_str(params, "run_id")
    application = ctx.application
    run = await application.run_manager.get_run(run_id)
    if run is None:
        raise JsonRpcError(RESOURCE_NOT_FOUND, "run not found")
    try:
        updated = await application.run_manager.cancel(run.id)
    except ValueError as exc:
        raise JsonRpcError(INVALID_STATE, str(exc)) from exc
    # cancel 没有对应 AgentEvent，这里显式广播 run.status。
    await ctx.connection.hub.broadcast(
        "run.status",
        {"run_id": run_id, "status": updated.status.value},
    )
    return {"run": updated}


async def run_interrupt(params: dict[str, Any], ctx: RpcContext) -> dict[str, Any]:
    """暂停（中断）Run：终态 INTERRUPTED，保留 Checkpoint，可被 recover 恢复。"""

    run_id = _require_str(params, "run_id")
    application = ctx.application
    run = await application.run_manager.get_run(run_id)
    if run is None:
        raise JsonRpcError(RESOURCE_NOT_FOUND, "run not found")
    try:
        updated = await application.run_manager.interrupt(run.id)
    except ValueError as exc:
        raise JsonRpcError(INVALID_STATE, str(exc)) from exc
    # interrupt 没有对应 AgentEvent，这里显式广播 run.status。
    await ctx.connection.hub.broadcast(
        "run.status",
        {"run_id": run_id, "status": updated.status.value},
    )
    return {"run": updated}


async def run_recover(params: dict[str, Any], ctx: RpcContext) -> dict[str, Any]:
    run_id = _require_str(params, "run_id")
    application = ctx.application
    run = await application.run_manager.get_run(run_id)
    if run is None:
        raise JsonRpcError(RESOURCE_NOT_FOUND, "run not found")

    # recover 的完整执行链（load history/summary → recover → wait → 写回
    # Conversation → Summary）统一由 ConversationService 收口，与 CLI 同路径。
    try:
        dispatch = await application.conversation_service.recover(run_id)
    except (KeyError, ValueError) as exc:
        raise JsonRpcError(INVALID_STATE, str(exc)) from exc
    return {
        "recovered_from_run_id": run.id,
        "run": dispatch.run,
        "result": dispatch.result,
    }


async def run_fork(params: dict[str, Any], ctx: RpcContext) -> dict[str, Any]:
    """从任意终态 Run 的任意事件点创建新 Run。

    ``mode`` 选择重跑语义（默认 restart 保持既有行为）：

    - "restart"（重来）：分叉点之后的工具重新执行，审批照常走；
    - "replay"（重放）：工具结果沿用源历史、一个都不执行，模型每步收到
      的输入与源 Run 请求存档逐字一致（换模型可做零副作用的受控对比）。
      replay 不支持 instruction 改写；存档轨迹走完而模型仍发起工具调用时，
      重放 Run 正常完结并在最终消息说明。
    """

    run_id = _require_str(params, "run_id")
    application = ctx.application
    run = await application.run_manager.get_run(run_id)
    if run is None:
        raise JsonRpcError(RESOURCE_NOT_FOUND, "run not found")
    if run.status not in TERMINAL_STATUSES:
        raise JsonRpcError(
            INVALID_STATE,
            f"only a terminal run can be forked (current: {run.status.value})",
        )

    event_sequence = params.get("event_sequence")
    if (
        not isinstance(event_sequence, int)
        or isinstance(event_sequence, bool)
        or event_sequence < 0
    ):
        raise JsonRpcError(
            RpcErrorCode.INVALID_PARAMS,
            "event_sequence must be a non-negative integer",
        )

    mode_value = params.get("mode", ForkMode.RESTART.value)
    try:
        mode = ForkMode(mode_value)
    except ValueError as exc:
        raise JsonRpcError(
            RpcErrorCode.INVALID_PARAMS,
            f"invalid mode: {mode_value!r} "
            f"(expected one of: {[item.value for item in ForkMode]})",
        ) from exc

    instruction = params.get("instruction")
    if instruction is not None and (
        not isinstance(instruction, str) or not instruction.strip()
    ):
        raise JsonRpcError(
            RpcErrorCode.INVALID_PARAMS,
            "instruction must be a non-empty string",
        )
    if mode is ForkMode.REPLAY and instruction is not None:
        raise JsonRpcError(
            RpcErrorCode.INVALID_PARAMS,
            "instruction cannot be combined with mode='replay': replay "
            "model inputs come from request archives verbatim",
        )

    provider = params.get("provider")
    if provider is not None:
        if not isinstance(provider, str) or not provider.strip():
            raise JsonRpcError(
                RpcErrorCode.INVALID_PARAMS,
                "provider must be a non-empty string",
            )
        # 提前校验 provider 已注册（避免分叉 Run 启动后才失败）。
        try:
            application.registry.get(provider)
        except UnsupportedProviderError as exc:
            raise JsonRpcError(RpcErrorCode.INVALID_PARAMS, str(exc)) from exc
    model = params.get("model")
    if model is not None and (
        not isinstance(model, str) or not model.strip()
    ):
        raise JsonRpcError(
            RpcErrorCode.INVALID_PARAMS,
            "model must be a non-empty string",
        )

    # 分叉的完整执行链（推导边界 → 复制会话 → 启动 → 写回）统一由
    # ConversationService 收口，与 dispatch / recover 同路径。
    try:
        dispatch = await application.conversation_service.fork(
            run_id,
            event_sequence=event_sequence,
            instruction=instruction,
            provider=provider,
            model=model,
            mode=mode,
        )
    except (KeyError, ValueError) as exc:
        raise JsonRpcError(INVALID_STATE, str(exc)) from exc
    return {
        "forked_from_run_id": run.id,
        "fork_event_sequence": event_sequence,
        "mode": mode.value,
        "run": dispatch.run,
        "conversation_id": dispatch.conversation_id,
        "result": dispatch.result,
    }


async def run_delete(params: dict[str, Any], ctx: RpcContext) -> dict[str, Any]:
    """删除一个终态 Run，并级联清理请求存档与相关分叉记录（不留孤儿）。

    级联范围（见 .scratch/trace-time-machine/spec.md“级联清理”）：
    - 本 Run 的请求存档（``model_request_archives``）；
    - 以本 Run 为父的分叉 Run：运行库与 Trace 库两侧的分叉血缘置空，
      分叉副本会话的 Run 级来源指针置空（会话级来源保留——源会话仍在）；
    - 本 Run 自身的运行库记录与 Trace 记录（含事件）。

    仅允许删除终态 Run；检查点与审批记录按既有 V1 生命周期保留为审计
    历史（它们的 store 没有删除语义，不在本工单范围）。
    """

    run_id = _require_str(params, "run_id")
    application = ctx.application
    run = await application.run_manager.get_run(run_id)
    if run is None:
        raise JsonRpcError(RESOURCE_NOT_FOUND, "run not found")
    if run.status not in TERMINAL_STATUSES:
        raise JsonRpcError(
            INVALID_STATE,
            f"only a terminal run can be deleted (current: {run.status.value})",
        )

    # 1) 请求存档：本 Run 的存档随 Run 删除。
    await application.request_archive_store.delete_run(run.id)
    # 2) 分叉血缘：以本 Run 为父的子分叉 Run，两侧注册表同步清空指针；
    #    分叉副本会话的 Run 级来源同步置空（源会话级来源保留）。
    await application.run_store.clear_fork_lineage_for_parents((run.id,))
    await application.trace_store.clear_fork_lineage_for_parents((run.id,))
    await application.conversation_store.clear_fork_provenance_by_source_run(
        run.id
    )
    # 3) Run 本体：Trace 侧（含事件）与运行库记录一并删除。
    await application.trace_store.delete(run.id)
    await application.run_store.delete(run.id)
    return {"deleted": True, "run_id": run.id}


def _require_str(params: dict[str, Any], key: str) -> str:
    value = params.get(key)
    if not isinstance(value, str) or not value:
        raise JsonRpcError(RpcErrorCode.INVALID_PARAMS, f"{key} is required")
    return value


def _positive_int(params: dict[str, Any], key: str, *, default: int) -> int:
    value = params.get(key, default)
    if not isinstance(value, int) or isinstance(value, bool) or value < 1:
        raise JsonRpcError(
            RpcErrorCode.INVALID_PARAMS,
            f"{key} must be a positive integer",
        )
    return value


def register(dispatcher: RpcDispatcher) -> None:
    dispatcher.register("run.list", run_list)
    dispatcher.register("run.get", run_get)
    dispatcher.register("run.cancel", run_cancel)
    dispatcher.register("run.interrupt", run_interrupt)
    dispatcher.register("run.recover", run_recover)
    dispatcher.register("run.fork", run_fork)
    dispatcher.register("run.delete", run_delete)
