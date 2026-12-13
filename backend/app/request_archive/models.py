"""模型请求存档的数据模型（Trace 时光机"重放模式"的数据地基）。

存档记录的是"当时真正发给模型的最终请求"：消息集、工具清单与摘要水位。
与上一步请求的公共前缀只落盘差异（``prefix_base_sequence`` +
``prefix_message_count`` + 差异尾部），读取时由 store 完整还原。
"""

from __future__ import annotations

from datetime import UTC, datetime

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.context import ConversationSummaryState
from app.models.types import Message, ToolDefinition


class ModelRequestArchive(BaseModel):
    """一次模型请求边界的完整存档（读取时已还原为完整请求）。

    - ``messages``：完整还原后的最终请求消息集，与当时实际发送的逐字一致；
    - ``stored_messages``：本行实际落盘的消息（全量快照或与基准行的差异
      尾部），用于审计存储体积；
    - ``prefix_base_sequence``：差异存储的基准行（同 Run 内更早的存档行），
      ``None`` 表示本行是全量快照；
    - ``prefix_message_count``：从基准行复用的公共前缀消息数；
    - ``summary_state``：本请求对应的滚动摘要水位（原始历史坐标）。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    run_id: str
    sequence: int = Field(ge=1)
    conversation_id: str | None = None
    provider: str | None = None
    model: str | None = None
    messages: tuple[Message, ...]
    tools: tuple[ToolDefinition, ...] = ()
    prefix_base_sequence: int | None = Field(default=None, ge=1)
    prefix_message_count: int = Field(default=0, ge=0)
    stored_messages: tuple[Message, ...] = ()
    summary_state: ConversationSummaryState | None = None
    max_output_tokens: int | None = Field(default=None, gt=0)
    created_at: datetime = Field(default_factory=lambda: datetime.now(UTC))

    @model_validator(mode="after")
    def validate_prefix_reference(self) -> ModelRequestArchive:
        """差异存储必须指明基准行；全量快照不得携带复用计数。"""

        if self.prefix_base_sequence is None and self.prefix_message_count > 0:
            raise ValueError("prefix_message_count requires prefix_base_sequence")
        if self.prefix_base_sequence is not None and self.sequence <= (
            self.prefix_base_sequence
        ):
            raise ValueError("prefix_base_sequence must precede sequence")
        return self


__all__ = ["ModelRequestArchive"]
