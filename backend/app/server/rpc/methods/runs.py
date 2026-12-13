"""run RPC methods。

run.recover 保持现有语义：旧 Run 保持 INTERRUPTED，创建新 Run，
``new_run.recovered_from_run_id = old_run.id``。不修改 Checkpoint recovery 协议。
run.fork 从任意终态 Run 的任意事件点重开一条岔路（新会话 + 新 Run），
完整执行链由 ConversationService.fork 收口，与 dispatch / recover 同路径。
"""

from __future__ import annotations

from typing import Any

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
    """从任意终态 Run 的任意事件点创建新 Run（工具重新执行，审批照常走）。"""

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

    instruction = params.get("instruction")
    if instruction is not None and (
        not isinstance(instruction, str) or not instruction.strip()
    ):
        raise JsonRpcError(
            RpcErrorCode.INVALID_PARAMS,
            "instruction must be a non-empty string",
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
        )
    except (KeyError, ValueError) as exc:
        raise JsonRpcError(INVALID_STATE, str(exc)) from exc
    return {
        "forked_from_run_id": run.id,
        "fork_event_sequence": event_sequence,
        "run": dispatch.run,
        "conversation_id": dispatch.conversation_id,
        "result": dispatch.result,
    }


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
