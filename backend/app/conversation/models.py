"""会话持久化使用的数据结构。"""

from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel, ConfigDict, Field


class Conversation(BaseModel):
    """一个可恢复的本地聊天会话。"""

    model_config = ConfigDict(extra="forbid")

    id: str
    title: str
    created_at: datetime
    updated_at: datetime
    message_count: int = Field(default=0, ge=0)
    # 分叉来源（仅分叉副本非空）：源自会话、源 Run 与分叉点事件序列号。
    # 源会话 / 源 Run 删除时由级联清理置回 NULL，保证不残留悬空指针。
    forked_from_conversation_id: str | None = None
    forked_from_run_id: str | None = None
    fork_event_sequence: int | None = Field(default=None, ge=0)
