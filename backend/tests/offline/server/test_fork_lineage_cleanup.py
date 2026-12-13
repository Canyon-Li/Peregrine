"""分叉血缘展示与级联清理离线测试（全部用离线假模型，不调用真实模型 API）。

工单 06 验收清单的外部行为（驱动接缝仍是 RPC 入口）：

- 会话列表（conversation.list）与详情（conversation.get）可见“分叉自哪个
  会话 / 哪次 Run 的哪一步”，并带源会话标题解析（fork_sources）；
- 嵌套分叉（岔路的岔路）血缘链完整可追溯：逐级可查父 Run / 父会话 /
  分叉点，运行库与 Trace 库两侧一致；
- 删除源会话或源 Run 时，相关分叉记录与请求存档级联清理，不留孤儿：
  - conversation.delete：本会话请求存档清空；分叉副本会话级来源置空；
    父 Run 属于本会话的分叉 Run 在运行库与 Trace 库两侧血缘置空；
    分叉副本自身的存档与数据完好；
  - run.delete：本 Run 存档与记录（运行库 + Trace）删除；子分叉 Run
    血缘两侧置空；分叉副本会话级来源保留（源会话仍在）。
"""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Sequence
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.application import Application
from app.memory import (
    MemoryMaintenanceConfig,
    MemoryReflectionConfig,
)
from app.models.adapter import ModelAdapter
from app.models.config import ModelSettings, ProviderConfig
from app.models.registry import ModelAdapterRegistry
from app.models.types import (
    ApiStyle,
    Message,
    MessageRole,
    ModelResponse,
    ModelUsage,
)
from app.server.app import create_app
from app.skill_learning import SkillLearningSettings

SOURCE_USER_MESSAGE = "跑源任务"


def _model_response(
    content: str,
    *,
    provider: str = "fake",
    model: str = "fake-model",
) -> ModelResponse:
    return ModelResponse(
        id="fake-response",
        provider=provider,
        model=model,
        message=Message(role=MessageRole.ASSISTANT, content=content),
        usage=ModelUsage(input_tokens=10, output_tokens=5, total_tokens=15),
    )


class _ScriptedAdapter(ModelAdapter):
    """按脚本顺序返回响应的离线适配器。"""

    def __init__(
        self,
        config: ProviderConfig,
        responses: Sequence[ModelResponse],
    ) -> None:
        super().__init__(config)
        self.responses = list(responses)
        self.requests: list[Any] = []

    async def complete(self, request: Any) -> ModelResponse:
        self.requests.append(request)
        return self.responses.pop(0)

    async def close(self) -> None:
        pass


class _BlockingAdapter(ModelAdapter):
    """第一次调用永久阻塞（制造 RUNNING 状态），之后正常返回。"""

    def __init__(self, config: ProviderConfig) -> None:
        super().__init__(config)
        self.started = asyncio.Event()
        self.calls = 0

    async def complete(self, request: Any) -> ModelResponse:
        self.calls += 1
        if self.calls == 1:
            self.started.set()
            await asyncio.Event().wait()
        return _model_response("完成")

    async def close(self) -> None:
        pass


@pytest.fixture
def make_app(tmp_path):
    """构造可注入假模型 registry 的 Application + Host app。"""

    def build(
        *,
        responses: Sequence[ModelResponse] | None = None,
        adapters: dict[str, ModelAdapter] | None = None,
    ) -> tuple[Any, Application, dict[str, ModelAdapter]]:
        config = ProviderConfig(
            provider="fake",
            model="fake-model",
            api_key=SecretStr("offline-test-key"),
            api_style=ApiStyle.CHAT_COMPLETIONS,
        )
        if adapters is None:
            adapter: ModelAdapter = _ScriptedAdapter(
                config,
                responses
                if responses is not None
                else [_model_response("已完成")],
            )
            adapters = {"fake": adapter}
        registry = ModelAdapterRegistry(ModelSettings(_env_file=None))
        for name, adapter in adapters.items():
            registry.register(name, lambda _config, a=adapter: a, config=config)

        application = Application(
            provider="fake",
            model="fake-model",
            database=tmp_path / "peregrine.db",
            tasks_dir=tmp_path / "tasks",
            mcp_config=tmp_path / "mcp.json",
            memory_dir=tmp_path / "memory",
            skills_user_dir=tmp_path / "skills-user",
            skills_project_dir=tmp_path / "skills-project",
            registry=registry,
            memory_reflection_config=MemoryReflectionConfig(
                _env_file=None, enabled=False
            ),
            memory_maintenance_config=MemoryMaintenanceConfig(
                _env_file=None, enabled=False
            ),
            skill_learning_settings=SkillLearningSettings(
                _env_file=None,
                skill_learning_enabled=False,
                skill_learning_data_dir=tmp_path / "skill-learning",
            ),
        )
        app = create_app(application)
        return app, application, adapters

    return build


def _rpc_request(
    request_id: int,
    method: str,
    params: dict[str, Any] | None = None,
) -> str:
    return json.dumps(
        {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
            "params": params or {},
        },
        ensure_ascii=False,
    )


def _rpc_call(
    websocket: Any,
    request_id: int,
    method: str,
    params: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """发送请求并接收直到匹配 id 的响应；期间的消息视为 notification。"""

    websocket.send_text(_rpc_request(request_id, method, params))
    notifications: list[dict[str, Any]] = []
    while True:
        message = json.loads(websocket.receive_text())
        if message.get("id") == request_id:
            return message, notifications
        notifications.append(message)


def _require_result(response: dict[str, Any]) -> dict[str, Any]:
    assert "error" not in response, f"unexpected error: {response.get('error')}"
    return response["result"]


def _drain_until(
    websocket: Any,
    predicate: Any,
    *,
    limit: int = 500,
) -> dict[str, Any]:
    """读取消息直到 predicate 命中并返回；中间消息丢弃。"""

    for _ in range(limit):
        message = json.loads(websocket.receive_text())
        if predicate(message):
            return message
    raise AssertionError("未在限次内等到目标消息")


def _create_conversation(websocket: Any, request_id: int) -> str:
    return _require_result(
        _rpc_call(websocket, request_id, "conversation.create")[0]
    )["conversation"]["id"]


def _send_and_get_run_id(
    websocket: Any,
    request_id: int,
    conversation_id: str,
    content: str,
) -> str:
    result = _require_result(
        _rpc_call(
            websocket,
            request_id,
            "conversation.send",
            {"conversation_id": conversation_id, "content": content},
        )[0]
    )
    return result["run"]["id"]


def _get_trace_events(
    websocket: Any,
    request_id: int,
    run_id: str,
) -> list[dict[str, Any]]:
    return _require_result(
        _rpc_call(websocket, request_id, "trace.get", {"run_id": run_id})[0]
    )["events"]


def _event_sequence_by_message_content(
    events: list[dict[str, Any]],
    content: str,
) -> int:
    """定位 assistant 消息内容对应的 model_completed 事件序列号。"""

    for event in events:
        if event["type"] == "model_completed":
            message = event.get("message") or {}
            if message.get("content") == content:
                return event["sequence"]
    raise AssertionError(f"未找到内容为 {content!r} 的 model_completed 事件")


def _fork(
    websocket: Any,
    request_id: int,
    run_id: str,
    last_content: str,
) -> dict[str, Any]:
    """在源 Run 最后一条 assistant 消息之后分叉，返回分叉响应。"""

    events = _get_trace_events(websocket, request_id, run_id)
    return _require_result(
        _rpc_call(
            websocket,
            request_id + 1,
            "run.fork",
            {
                "run_id": run_id,
                "event_sequence": _event_sequence_by_message_content(
                    events, last_content
                ),
            },
        )[0]
    )


def _get_conversation(
    websocket: Any,
    request_id: int,
    conversation_id: str,
) -> dict[str, Any]:
    return _require_result(
        _rpc_call(
            websocket,
            request_id,
            "conversation.get",
            {"conversation_id": conversation_id},
        )[0]
    )


def _list_conversations(websocket: Any, request_id: int) -> dict[str, Any]:
    return _require_result(
        _rpc_call(websocket, request_id, "conversation.list", {"limit": 50})[0]
    )


def _get_run(websocket: Any, request_id: int, run_id: str) -> dict[str, Any]:
    return _require_result(
        _rpc_call(websocket, request_id, "run.get", {"run_id": run_id})[0]
    )["run"]


def _get_trace_run(
    websocket: Any,
    request_id: int,
    run_id: str,
) -> dict[str, Any]:
    return _require_result(
        _rpc_call(websocket, request_id, "trace.get", {"run_id": run_id})[0]
    )["run"]


def _archive_count(client: TestClient, store: Any, run_id: str) -> int:
    return len(
        client.portal.call(lambda: store.list_for_run(run_id))
    )


# ---------------------------------------------------------------------------
# 会话列表与详情可见分叉来源
# ---------------------------------------------------------------------------


def test_conversation_list_and_get_expose_fork_lineage(make_app) -> None:
    app, application, _ = make_app(
        responses=[
            _model_response("源任务完成"),
            _model_response("岔路完成"),
        ]
    )
    with TestClient(app) as client:
        with client.websocket_connect("/rpc") as websocket:
            conversation_id = _create_conversation(websocket, 1)
            source_run_id = _send_and_get_run_id(
                websocket, 2, conversation_id, SOURCE_USER_MESSAGE
            )
            forked = _fork(websocket, 3, source_run_id, "源任务完成")
            fork_conversation_id = forked["conversation_id"]
            fork_run_id = forked["run"]["id"]
            assert forked["run"]["status"] == "completed"

            # 详情：分叉副本携带完整来源（源自会话 / 源 Run / 分叉点）。
            detail = _get_conversation(websocket, 4, fork_conversation_id)
            fork_conversation = detail["conversation"]
            sequence_a = _event_sequence_by_message_content(
                _get_trace_events(websocket, 5, source_run_id), "源任务完成"
            )
            assert (
                fork_conversation["forked_from_conversation_id"]
                == conversation_id
            )
            assert fork_conversation["forked_from_run_id"] == source_run_id
            assert fork_conversation["fork_event_sequence"] == sequence_a
            # 详情解析出源会话标题。
            assert detail["fork_sources"] == {conversation_id: "跑源任务"}

            # 原会话没有分叉来源。
            source_detail = _get_conversation(websocket, 6, conversation_id)
            source_conversation = source_detail["conversation"]
            assert source_conversation["forked_from_conversation_id"] is None
            assert source_conversation["forked_from_run_id"] is None
            assert source_conversation["fork_event_sequence"] is None
            assert source_detail["fork_sources"] == {}

            # 列表：分叉副本可见同样的来源，且带源会话标题。
            listing = _list_conversations(websocket, 7)
            by_id = {
                conversation["id"]: conversation
                for conversation in listing["conversations"]
            }
            assert (
                by_id[fork_conversation_id]["forked_from_conversation_id"]
                == conversation_id
            )
            assert by_id[fork_conversation_id]["forked_from_run_id"] == (
                source_run_id
            )
            assert listing["fork_sources"] == {conversation_id: "跑源任务"}

            # 运行库与 Trace 库两侧的血缘与会话级来源一致。
            fork_run = _get_run(websocket, 8, fork_run_id)
            assert fork_run["forked_from_run_id"] == source_run_id
            assert fork_run["fork_event_sequence"] == sequence_a
            fork_trace = _get_trace_run(websocket, 9, fork_run_id)
            assert fork_trace["forked_from_run_id"] == source_run_id
            assert fork_trace["fork_event_sequence"] == sequence_a

            # 分叉副本会话确实在库里（消息继承自源会话前缀）。
            messages = client.portal.call(
                lambda: application.conversation_store.load_messages(
                    fork_conversation_id
                )
            )
            assert messages[0].content == SOURCE_USER_MESSAGE


# ---------------------------------------------------------------------------
# 嵌套分叉：血缘链（祖父 → 父 → 子）完整可追溯
# ---------------------------------------------------------------------------


def test_nested_fork_lineage_chain_fully_traceable(make_app) -> None:
    app, _, _ = make_app(
        responses=[
            _model_response("源任务完成"),
            _model_response("岔路一号完成"),
            _model_response("岔路二号完成"),
        ]
    )
    with TestClient(app) as client:
        with client.websocket_connect("/rpc") as websocket:
            conversation_a = _create_conversation(websocket, 1)
            run_a = _send_and_get_run_id(
                websocket, 2, conversation_a, SOURCE_USER_MESSAGE
            )
            fork_b = _fork(websocket, 3, run_a, "源任务完成")
            conversation_b = fork_b["conversation_id"]
            run_b = fork_b["run"]["id"]
            assert fork_b["run"]["status"] == "completed"

            # 嵌套分叉：岔路的岔路。
            fork_c = _fork(websocket, 10, run_b, "岔路一号完成")
            conversation_c = fork_c["conversation_id"]
            run_c = fork_c["run"]["id"]
            assert fork_c["run"]["status"] == "completed"

            # 会话级链条逐级可查：C → B → A。
            detail_b = _get_conversation(websocket, 11, conversation_b)[
                "conversation"
            ]
            detail_c = _get_conversation(websocket, 12, conversation_c)[
                "conversation"
            ]
            assert detail_b["forked_from_conversation_id"] == conversation_a
            assert detail_b["forked_from_run_id"] == run_a
            assert detail_c["forked_from_conversation_id"] == conversation_b
            assert detail_c["forked_from_run_id"] == run_b

            # 分叉点逐级可查（事件序列号随级传递）。
            sequence_a = _event_sequence_by_message_content(
                _get_trace_events(websocket, 13, run_a), "源任务完成"
            )
            sequence_b = _event_sequence_by_message_content(
                _get_trace_events(websocket, 14, run_b), "岔路一号完成"
            )
            assert detail_b["fork_event_sequence"] == sequence_a
            assert detail_c["fork_event_sequence"] == sequence_b

            # Run 级链条逐级可查，且运行库与 Trace 库两侧一致。
            trace_c = _get_trace_run(websocket, 15, run_c)
            assert trace_c["forked_from_run_id"] == run_b
            assert trace_c["fork_event_sequence"] == sequence_b
            run_c_detail = _get_run(websocket, 16, run_c)
            assert run_c_detail["forked_from_run_id"] == run_b
            assert run_c_detail["fork_event_sequence"] == sequence_b

            # 列表：两级分叉副本都解析出各自的源会话标题。
            listing = _list_conversations(websocket, 17)
            assert listing["fork_sources"][conversation_a] == "跑源任务"
            assert listing["fork_sources"][conversation_b].endswith("（分叉）")


# ---------------------------------------------------------------------------
# 级联清理：删除源会话
# ---------------------------------------------------------------------------


def test_delete_source_conversation_cascades_archives_and_fork_records(
    make_app,
) -> None:
    app, application, _ = make_app(
        responses=[
            _model_response("源任务完成"),
            _model_response("岔路完成"),
            _model_response("副本继续完成"),
        ]
    )
    with TestClient(app) as client:
        with client.websocket_connect("/rpc") as websocket:
            conversation_a = _create_conversation(websocket, 1)
            run_a = _send_and_get_run_id(
                websocket, 2, conversation_a, SOURCE_USER_MESSAGE
            )
            fork_b = _fork(websocket, 3, run_a, "源任务完成")
            conversation_b = fork_b["conversation_id"]
            run_b = fork_b["run"]["id"]

            archive_store = application.request_archive_store

            # 前置：源 Run 与分叉 Run 都有请求存档。
            assert _archive_count(client, archive_store, run_a) >= 1
            fork_archive_count = _archive_count(client, archive_store, run_b)
            assert fork_archive_count >= 1

            # 删除源会话。
            deleted = _require_result(
                _rpc_call(
                    websocket,
                    4,
                    "conversation.delete",
                    {"conversation_id": conversation_a},
                )[0]
            )
            assert deleted["deleted"] is True

            # 源会话请求存档清空（无孤儿）；分叉副本存档完好。
            assert _archive_count(client, archive_store, run_a) == 0
            assert (
                _archive_count(client, archive_store, run_b)
                == fork_archive_count
            )

            # 源会话不存在；分叉副本会话仍在且消息完好。
            message, _ = _rpc_call(
                websocket,
                5,
                "conversation.get",
                {"conversation_id": conversation_a},
            )
            assert message["error"]["code"] == -32000  # RESOURCE_NOT_FOUND
            detail_b = _get_conversation(websocket, 6, conversation_b)
            assert len(detail_b["messages"]) >= 1
            assert detail_b["messages"][0]["content"] == SOURCE_USER_MESSAGE

            # 分叉副本的会话级来源被级联置空（无悬空指针）。
            fork_conversation = detail_b["conversation"]
            assert fork_conversation["forked_from_conversation_id"] is None
            assert fork_conversation["forked_from_run_id"] is None
            assert fork_conversation["fork_event_sequence"] is None

            # 分叉 Run 的血缘在运行库与 Trace 库两侧被级联置空。
            run_b_detail = _get_run(websocket, 7, run_b)
            assert run_b_detail["forked_from_run_id"] is None
            assert run_b_detail["fork_event_sequence"] is None
            assert run_b_detail["fork_message_boundary"] is None
            trace_b = _get_trace_run(websocket, 8, run_b)
            assert trace_b["forked_from_run_id"] is None
            assert trace_b["fork_event_sequence"] is None

            # 列表不再出现分叉来源。
            listing = _list_conversations(websocket, 9)
            assert listing["fork_sources"] == {}

            # 分叉副本仍可继续用（发消息 → 新 Run 正常完成）。
            run_id = _send_and_get_run_id(
                websocket, 10, conversation_b, "副本继续"
            )
            assert _get_run(websocket, 11, run_id)["status"] == "completed"


# ---------------------------------------------------------------------------
# 级联清理：删除源 Run
# ---------------------------------------------------------------------------


def test_delete_source_run_cascades_and_detaches_child_lineage(make_app) -> None:
    app, application, _ = make_app(
        responses=[
            _model_response("源任务完成"),
            _model_response("岔路一号完成"),
            _model_response("岔路二号完成"),
        ]
    )
    with TestClient(app) as client:
        with client.websocket_connect("/rpc") as websocket:
            conversation_a = _create_conversation(websocket, 1)
            run_a = _send_and_get_run_id(
                websocket, 2, conversation_a, SOURCE_USER_MESSAGE
            )
            fork_b = _fork(websocket, 3, run_a, "源任务完成")
            conversation_b = fork_b["conversation_id"]
            run_b = fork_b["run"]["id"]
            fork_c = _fork(websocket, 10, run_b, "岔路一号完成")
            conversation_c = fork_c["conversation_id"]
            run_c = fork_c["run"]["id"]

            archive_store = application.request_archive_store

            assert _archive_count(client, archive_store, run_a) >= 1
            assert _archive_count(client, archive_store, run_b) >= 1
            count_c = _archive_count(client, archive_store, run_c)
            assert count_c >= 1

            # 删除中间一级的源 Run（C 的父 Run，A 的子分叉 Run）。
            deleted = _require_result(
                _rpc_call(websocket, 11, "run.delete", {"run_id": run_b})[0]
            )
            assert deleted == {"deleted": True, "run_id": run_b}

            # 被删 Run 的存档清空；祖父与孙辈存档不受影响。
            assert _archive_count(client, archive_store, run_b) == 0
            assert _archive_count(client, archive_store, run_a) >= 1
            assert _archive_count(client, archive_store, run_c) == count_c

            # 被删 Run 从运行库与 Trace 库两侧消失。
            message, _ = _rpc_call(websocket, 12, "run.get", {"run_id": run_b})
            assert message["error"]["code"] == -32000
            message, _ = _rpc_call(websocket, 13, "trace.get", {"run_id": run_b})
            assert message["error"]["code"] == -32000

            # 孙辈（C）的 Run 级血缘随父 Run 删除被两侧置空。
            run_c_detail = _get_run(websocket, 14, run_c)
            assert run_c_detail["forked_from_run_id"] is None
            assert run_c_detail["fork_event_sequence"] is None
            trace_c = _get_trace_run(websocket, 15, run_c)
            assert trace_c["forked_from_run_id"] is None
            assert trace_c["fork_event_sequence"] is None

            # C 的会话级来源保留“分叉自哪个会话”（源会话 B 仍在），
            # 只有 Run 级指针被清空。
            detail_c = _get_conversation(websocket, 16, conversation_c)
            assert (
                detail_c["conversation"]["forked_from_conversation_id"]
                == conversation_b
            )
            assert detail_c["conversation"]["forked_from_run_id"] is None
            assert detail_c["conversation"]["fork_event_sequence"] is None
            assert detail_c["fork_sources"][conversation_b].endswith("（分叉）")

            # 祖父级（A → B 的会话级来源与 Run 血缘）不受影响。
            detail_b = _get_conversation(websocket, 17, conversation_b)
            assert (
                detail_b["conversation"]["forked_from_conversation_id"]
                == conversation_a
            )
            assert detail_b["conversation"]["forked_from_run_id"] == run_a
            run_a_detail = _get_run(websocket, 18, run_a)
            assert run_a_detail["status"] == "completed"

            # B 的会话本体与消息不受 Run 删除影响。
            assert len(detail_b["messages"]) >= 1


# ---------------------------------------------------------------------------
# run.delete：参数与状态校验
# ---------------------------------------------------------------------------


def test_run_delete_validations(make_app) -> None:
    app, _, _ = make_app(responses=[_model_response("源任务完成")])
    with TestClient(app) as client:
        with client.websocket_connect("/rpc") as websocket:
            # 不存在的 Run。
            message, _ = _rpc_call(websocket, 1, "run.delete", {"run_id": "none"})
            assert message["error"]["code"] == -32000  # RESOURCE_NOT_FOUND

            conversation_id = _create_conversation(websocket, 2)
            run_id = _send_and_get_run_id(
                websocket, 3, conversation_id, SOURCE_USER_MESSAGE
            )
            # 终态 Run 可删除。
            deleted = _require_result(
                _rpc_call(websocket, 4, "run.delete", {"run_id": run_id})[0]
            )
            assert deleted["deleted"] is True
            message, _ = _rpc_call(websocket, 5, "run.get", {"run_id": run_id})
            assert message["error"]["code"] == -32000

    # RUNNING 的 Run 不能删除：独立应用 + 阻塞模型制造 RUNNING 状态。
    blocking_app, _, blocking_adapters = make_app(
        adapters={"fake": _BlockingAdapter(
            ProviderConfig(
                provider="fake",
                model="fake-model",
                api_key=SecretStr("offline-test-key"),
                api_style=ApiStyle.CHAT_COMPLETIONS,
            )
        )}
    )
    with TestClient(blocking_app) as client:
        with client.websocket_connect("/rpc") as websocket:
            conversation_id = _create_conversation(websocket, 1)
            websocket.send_text(
                _rpc_request(
                    2,
                    "conversation.send",
                    {
                        "conversation_id": conversation_id,
                        "content": SOURCE_USER_MESSAGE,
                    },
                )
            )
            blocking = blocking_adapters["fake"]
            for _ in range(300):
                if isinstance(blocking, _BlockingAdapter) and (
                    blocking.started.is_set()
                ):
                    break
                time.sleep(0.01)
            started = _drain_until(
                websocket,
                lambda msg: (
                    msg.get("method") == "agent.event"
                    and msg["params"].get("type") == "agent_started"
                ),
            )
            running_run_id = started["params"]["run_id"]

            message, _ = _rpc_call(
                websocket, 3, "run.delete", {"run_id": running_run_id}
            )
            assert message["error"]["code"] == -32001  # INVALID_STATE

            # 清理：取消阻塞中的 Run。
            result = _require_result(
                _rpc_call(
                    websocket, 4, "run.cancel", {"run_id": running_run_id}
                )[0]
            )
            assert result["run"]["status"] == "cancelled"
