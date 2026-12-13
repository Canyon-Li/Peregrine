"""本地会话及消息持久化。

分叉推导（``app.conversation.fork``）依赖 ``app.agent.events``，而
``app.tools`` 经由权限 store 反向依赖本包；为避免循环导入，fork 模块只在
``ConversationService`` 内按需导入，不在包 ``__init__`` 中导出。
"""

from .inputs import (
    ConversationInput,
    ConversationSource,
    TriggerContext,
)
from .models import Conversation
from .store import DEFAULT_DATABASE_PATH, SQLiteConversationStore

__all__ = [
    "DEFAULT_DATABASE_PATH",
    "Conversation",
    "ConversationInput",
    "ConversationSource",
    "SQLiteConversationStore",
    "TriggerContext",
]
