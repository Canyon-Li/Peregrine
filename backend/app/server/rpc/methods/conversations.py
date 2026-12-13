"""conversation RPC methods。

conversation.send 必须继续走 ``ConversationService.dispatch``（统一
load → Run → 写回），RPC 层禁止自己复制执行链。
conversation.delete 负责级联清理：请求存档、相关分叉记录随删除清空。
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from app.application import title_from_content
from app.conversation import (
    Conversation,
    ConversationSource,
    SQLiteConversationStore,
    TriggerContext,
)
from app.models.types import AgentMode

from ..dispatcher import RpcContext, RpcDispatcher
from ..protocol import RESOURCE_NOT_FOUND, JsonRpcError, RpcErrorCode


async def conversation_list(
    params: dict[str, Any],
    ctx: RpcContext,
) -> dict[str, Any]:
    limit = _positive_int(params, "limit", default=50)
    store = ctx.application.conversation_store
    conversations = await store.list(limit=limit)
    fork_sources = await _fork_sources(store, conversations)
    return {
        "conversations": conversations,
        "count": len(conversations),
        "fork_sources": fork_sources,
    }


async def conversation_get(
    params: dict[str, Any],
    ctx: RpcContext,
) -> dict[str, Any]:
    conversation_id = _require_str(params, "conversation_id")
    application = ctx.application
    conversation = await application.conversation_store.get(conversation_id)
    if conversation is None:
        raise JsonRpcError(RESOURCE_NOT_FOUND, "conversation not found")
    messages = await application.conversation_store.load_messages(conversation_id)
    fork_sources = await _fork_sources(
        application.conversation_store, [conversation]
    )
    return {
        "conversation": conversation,
        "messages": messages,
        "fork_sources": fork_sources,
    }


async def _fork_sources(
    store: SQLiteConversationStore,
    conversations: Sequence[Conversation],
) -> dict[str, str]:
    """解析分叉副本的源会话标题：{源会话 ID: 当前标题}。

    源会话删除时分叉来源会被级联清理置空，因此这里的来源 ID 仍指向
    存活会话；标题实时解析，不落快照。
    """

    source_ids = [
        conversation.forked_from_conversation_id
        for conversation in conversations
        if conversation.forked_from_conversation_id is not None
    ]
    if not source_ids:
        return {}
    return await store.titles(source_ids)


async def conversation_create(
    params: dict[str, Any],
    ctx: RpcContext,
) -> dict[str, Any]:
    title = params.get("title")
    if title is not None and (not isinstance(title, str) or not title.strip()):
        raise JsonRpcError(RpcErrorCode.INVALID_PARAMS, "title must be a string")
    conversation = await ctx.application.conversation_store.create(
        title=title or "新会话"
    )
    return {"conversation": conversation}


async def conversation_send(
    params: dict[str, Any],
    ctx: RpcContext,
) -> dict[str, Any]:
    conversation_id = _require_str(params, "conversation_id")
    content = _require_str(params, "content")
    if not content.strip():
        raise JsonRpcError(RpcErrorCode.INVALID_PARAMS, "content must be non-empty")

    # 可选执行模式：normal（默认）/ plan。
    mode = AgentMode.NORMAL
    raw_mode = params.get("mode")
    if raw_mode is not None:
        try:
            mode = AgentMode(raw_mode)
        except ValueError as exc:
            raise JsonRpcError(
                RpcErrorCode.INVALID_PARAMS,
                f"invalid mode: {raw_mode}",
            ) from exc

    application = ctx.application
    conversation = await application.conversation_store.get(conversation_id)
    if conversation is None:
        raise JsonRpcError(RESOURCE_NOT_FOUND, "conversation not found")

    # 统一执行入口：禁止 RPC 层自己 load history → start → save。
    dispatch = await application.conversation_service.dispatch(
        conversation_id=conversation_id,
        content=content,
        trigger=TriggerContext(source=ConversationSource.MANUAL),
        mode=mode,
    )
    # 新会话第一次手动发送 → 复用现有标题生成逻辑。
    if conversation.title == "新会话":
        await application.conversation_store.rename(
            conversation_id,
            title_from_content(content),
        )
    return {
        "conversation_id": conversation_id,
        "run": dispatch.run,
        "result": dispatch.result,
        "content": dispatch.result.content,
        # Plan Mode：本轮创建 / 更新的 PENDING Task ID（normal 为 null）。
        "plan_task_id": dispatch.result.plan_task_id,
    }


async def conversation_rename(
    params: dict[str, Any],
    ctx: RpcContext,
) -> dict[str, Any]:
    conversation_id = _require_str(params, "conversation_id")
    title = _require_str(params, "title")
    try:
        conversation = await ctx.application.conversation_store.rename(
            conversation_id, title
        )
    except KeyError as exc:
        raise JsonRpcError(RESOURCE_NOT_FOUND, str(exc)) from exc
    return {"conversation": conversation}


async def conversation_delete(
    params: dict[str, Any],
    ctx: RpcContext,
) -> dict[str, Any]:
    """删除会话，并级联清理其请求存档与相关分叉记录（不留孤儿）。

    级联范围（见 .scratch/trace-time-machine/spec.md“级联清理”）：
    - 本会话全部 Run 的请求存档（``model_request_archives``）；
    - 分叉自本会话的副本：会话级分叉来源置空；
    - 父 Run 属于本会话的分叉 Run：运行库与 Trace 库两侧的分叉血缘置空。

    分叉副本会话本身不删除——它是独立完整的副本；只清理指向被删会话的
    来源指针。消息与摘要经外键级联 / 独立清理；Run 与 Trace 历史保持既有
    行为（随删除的会话保留为审计记录，非本工单范围）。
    """

    conversation_id = _require_str(params, "conversation_id")
    application = ctx.application
    conversation = await application.conversation_store.get(conversation_id)
    if conversation is None:
        raise JsonRpcError(RESOURCE_NOT_FOUND, "conversation not found")

    # 1) 请求存档：本会话全部 Run 的存档随会话删除。
    await application.request_archive_store.delete_conversation(conversation.id)
    # 2) 分叉血缘：父 Run 在本会话下的分叉 Run，两侧注册表同步清空指针。
    parent_run_ids = await application.run_store.list_ids_for_conversation(
        conversation.id
    )
    if parent_run_ids:
        await application.run_store.clear_fork_lineage_for_parents(
            parent_run_ids
        )
        await application.trace_store.clear_fork_lineage_for_parents(
            parent_run_ids
        )
    # 3) 会话级分叉来源：分叉自本会话的副本置空来源字段。
    await application.conversation_store.clear_fork_provenance_by_source_conversation(
        conversation.id
    )
    # 4) 会话本体（消息经外键级联删除）。
    await application.conversation_store.delete(conversation.id)
    return {"deleted": True}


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
    dispatcher.register("conversation.list", conversation_list)
    dispatcher.register("conversation.get", conversation_get)
    dispatcher.register("conversation.create", conversation_create)
    dispatcher.register("conversation.send", conversation_send)
    dispatcher.register("conversation.rename", conversation_rename)
    dispatcher.register("conversation.delete", conversation_delete)
