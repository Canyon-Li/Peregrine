"""run.fork RPC 离线测试（全部用离线假模型，不调用真实模型 API）。

唯一新接缝是分叉 RPC 入口：测试经由 run.fork 驱动全链路（推导边界 →
复制会话 → 启动新 Run → 写回），断言工单 01 验收清单的外部行为：

- 任意终态 Run（COMPLETED / FAILED / CANCELLED / INTERRUPTED）的任意事件点
  可分叉出新 Run；
- 新会话历史正确截断在事件对应的消息边界，工具轮协议结构完整；
- 源会话与源 Run 既有数据一字不改；
- 改写指令与 provider / model 覆盖（不改全局配置）；
- 父 Run + 分叉点在运行库（run.get）与 Trace 库（trace.get）两侧可查，嵌套
  分叉可追溯；
- 工具照常走审批门控，不继承源会话放行规则；
- token 用量独立入账。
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
from app.context.summary import (
    ConversationSummaryState,
    RollingConversationSummary,
)
from app.conversation.fork import DEFAULT_FORK_INSTRUCTION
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
    ToolCall,
    ToolDefinition,
    ToolPermission,
)
from app.server.app import create_app
from app.skill_learning import SkillLearningSettings
from app.tools.approval import ApprovalScope
from app.tools.base import BaseTool
from app.tools.permissions.rule_factory import build_safe_rule

SOURCE_USER_MESSAGE = "跑源任务"


def _model_response(
    content: str = "已完成",
    tool_calls: tuple[ToolCall, ...] = (),
    *,
    provider: str = "fake",
    model: str = "fake-model",
) -> ModelResponse:
    return ModelResponse(
        id="fake-response",
        provider=provider,
        model=model,
        message=Message(
            role=MessageRole.ASSISTANT,
            content=content,
            tool_calls=tool_calls,
        ),
        usage=ModelUsage(input_tokens=10, output_tokens=5, total_tokens=15),
    )


def _tool_call(call_id: str, value: int) -> ToolCall:
    return ToolCall(id=call_id, name="echo_probe", arguments={"value": value})


def _approval_call(call_id: str, value: int) -> ToolCall:
    return ToolCall(id=call_id, name="approval_probe", arguments={"value": value})


class RepeatingFakeAdapter(ModelAdapter):
    """每次调用都返回同一个响应的离线适配器。"""

    def __init__(self, config: ProviderConfig, response: ModelResponse) -> None:
        super().__init__(config)
        self.response = response
        self.requests: list[Any] = []

    async def complete(self, request: Any) -> ModelResponse:
        self.requests.append(request)
        return self.response

    async def close(self) -> None:
        pass


class ScriptedFakeAdapter(ModelAdapter):
    """按脚本顺序返回响应的离线适配器（多步 / 失败注入用）。"""

    def __init__(
        self,
        config: ProviderConfig,
        responses: Sequence[ModelResponse | Exception],
    ) -> None:
        super().__init__(config)
        self.responses = list(responses)
        self.requests: list[Any] = []

    async def complete(self, request: Any) -> ModelResponse:
        self.requests.append(request)
        response = self.responses.pop(0)
        if isinstance(response, Exception):
            raise response
        return response

    async def close(self) -> None:
        pass


class FirstCallBlockingAdapter(ModelAdapter):
    """第一次调用永久阻塞（供 cancel / interrupt 制造终态），之后正常返回。"""

    def __init__(self, config: ProviderConfig, response: ModelResponse) -> None:
        super().__init__(config)
        self.response = response
        self.started = asyncio.Event()
        self.calls = 0

    async def complete(self, request: Any) -> ModelResponse:
        self.calls += 1
        if self.calls == 1:
            self.started.set()
            await asyncio.Event().wait()
        return self.response

    async def close(self) -> None:
        pass


class EchoRequestModelAdapter(ModelAdapter):
    """返回以请求模型为标识的响应（验证按 Run 解析模型覆盖）。"""

    def __init__(self, config: ProviderConfig, content: str) -> None:
        super().__init__(config)
        self.content = content
        self.requests: list[Any] = []

    async def complete(self, request: Any) -> ModelResponse:
        self.requests.append(request)
        return ModelResponse(
            id="fake-response",
            provider=self.config.provider,
            model=request.model or self.config.model,
            message=Message(role=MessageRole.ASSISTANT, content=self.content),
            usage=ModelUsage(input_tokens=10, output_tokens=5, total_tokens=15),
        )

    async def close(self) -> None:
        pass


class EchoProbeTool(BaseTool):
    """ALLOWED 档位的探测工具：记录执行次数（工具重新执行的证据）。"""

    definition = ToolDefinition(
        name="echo_probe",
        description="直接回显参数的探测工具",
        parameters={
            "type": "object",
            "properties": {"value": {"type": "integer"}},
            "required": ["value"],
        },
    )

    def __init__(self) -> None:
        self.executions = 0

    async def execute(self, arguments: dict[str, object]) -> str:
        self.executions += 1
        return f"echo-{arguments.get('value')}"


class ApprovalProbeTool(BaseTool):
    """HUMAN_APPROVAL 档位的探测工具（审批门控用）。"""

    definition = ToolDefinition(
        name="approval_probe",
        description="需要审批的探测工具",
        parameters={
            "type": "object",
            "properties": {"value": {"type": "integer"}},
            "required": ["value"],
        },
        permission=ToolPermission.HUMAN_APPROVAL,
    )

    def __init__(self) -> None:
        self.executions = 0

    async def execute(self, arguments: dict[str, object]) -> str:
        self.executions += 1
        return f"probe-{arguments.get('value')}"


@pytest.fixture
def make_app(tmp_path):
    """构造可注入假模型 registry 的 Application + Host app。"""

    def build(
        *,
        blocking: bool = False,
        responses: Sequence[ModelResponse | Exception] | None = None,
        adapters: dict[str, ModelAdapter] | None = None,
    ) -> tuple[Any, Application, dict[str, ModelAdapter]]:
        config = ProviderConfig(
            provider="fake",
            model="fake-model",
            api_key=SecretStr("offline-test-key"),
            api_style=ApiStyle.CHAT_COMPLETIONS,
        )
        if adapters is None:
            if blocking:
                adapter: ModelAdapter = FirstCallBlockingAdapter(
                    config, _model_response("岔路完成")
                )
            elif responses is not None:
                adapter = ScriptedFakeAdapter(config, responses)
            else:
                adapter = RepeatingFakeAdapter(config, _model_response("已完成"))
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


def _drain_until(websocket: Any, predicate: Any, *, limit: int = 500) -> dict[str, Any]:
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
) -> tuple[str, dict[str, Any]]:
    result = _require_result(
        _rpc_call(
            websocket,
            request_id,
            "conversation.send",
            {"conversation_id": conversation_id, "content": content},
        )[0]
    )
    return result["run"]["id"], result


def _trace_run_and_events(
    websocket: Any,
    request_id: int,
    run_id: str,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    trace = _require_result(
        _rpc_call(websocket, request_id, "trace.get", {"run_id": run_id})[0]
    )
    return trace["run"], trace["events"]


def _get_run(websocket: Any, request_id: int, run_id: str) -> dict[str, Any]:
    return _require_result(
        _rpc_call(websocket, request_id, "run.get", {"run_id": run_id})[0]
    )["run"]


def _get_messages(
    websocket: Any,
    request_id: int,
    conversation_id: str,
) -> list[dict[str, Any]]:
    return _require_result(
        _rpc_call(
            websocket,
            request_id,
            "conversation.get",
            {"conversation_id": conversation_id},
        )[0]
    )["messages"]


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


def _register_tool(application: Application, tool: BaseTool) -> None:
    application.tool_registry.register(tool)


# ---------------------------------------------------------------------------
# 分叉：截断边界 + 源数据不可变
# ---------------------------------------------------------------------------


def test_fork_truncates_history_at_event_boundary_and_keeps_source_untouched(
    make_app,
) -> None:
    app, application, adapters = make_app(
        responses=[
            _model_response(tool_calls=(_tool_call("ec-1", 1),)),
            _model_response(content="中间结论"),
            # 分叉 Run：从分叉点起工具重新执行（新的工具轮 ec-2）。
            _model_response(tool_calls=(_tool_call("ec-2", 2),)),
            _model_response(content="岔路完成"),
        ]
    )
    echo = EchoProbeTool()
    with TestClient(app) as client:
        with client.websocket_connect("/rpc") as websocket:
            _register_tool_for_test(client, application, echo)
            conversation_id = _create_conversation(websocket, 1)
            source_run_id, _ = _send_and_get_run_id(
                websocket, 2, conversation_id, SOURCE_USER_MESSAGE
            )

            _, events = _trace_run_and_events(websocket, 3, source_run_id)
            # 分叉点：第一个工具结果完成的事件（工具轮结束、后续内容之前）。
            fork_sequence = next(
                e["sequence"]
                for e in events
                if e["type"] == "tool_completed"
                and e["tool_result"]["tool_call_id"] == "ec-1"
            )

            forked = _require_result(
                _rpc_call(
                    websocket,
                    4,
                    "run.fork",
                    {
                        "run_id": source_run_id,
                        "event_sequence": fork_sequence,
                        "instruction": "换个思路继续",
                    },
                )[0]
            )

            # 分叉结果：新 Run 完成，指向父 Run 与分叉点。
            assert forked["forked_from_run_id"] == source_run_id
            assert forked["fork_event_sequence"] == fork_sequence
            fork_run = forked["run"]
            assert fork_run["status"] == "completed"
            fork_conversation_id = forked["conversation_id"]
            assert fork_conversation_id != conversation_id

            # 新会话历史 = 协议完整前缀（工具轮 tool_calls / 结果配对完整）
            # + 新指令 + 分叉 Run 从分叉点起的重新执行；分叉点之后的内容
            # （“中间结论”）不带入。
            messages = _get_messages(websocket, 5, fork_conversation_id)
            assert [m["role"] for m in messages] == [
                "user",
                "assistant",
                "tool",
                "user",
                "assistant",
                "tool",
                "assistant",
            ]
            assert messages[0]["content"] == SOURCE_USER_MESSAGE
            assert messages[1]["tool_calls"][0]["id"] == "ec-1"
            assert messages[1]["tool_calls"][0]["name"] == "echo_probe"
            assert messages[2]["tool_call_id"] == "ec-1"
            assert json.loads(messages[2]["content"])["output"] == "echo-1"
            assert messages[3]["content"] == "换个思路继续"
            assert messages[4]["tool_calls"][0]["id"] == "ec-2"
            assert messages[5]["tool_call_id"] == "ec-2"
            assert json.loads(messages[5]["content"])["output"] == "echo-2"
            assert messages[6]["content"] == "岔路完成"
            assert "中间结论" not in [
                m.get("content") for m in messages
            ]

            # 源会话与源 Run 一字不改。
            source_messages = _get_messages(websocket, 6, conversation_id)
            assert len(source_messages) == 4
            assert source_messages[0]["content"] == SOURCE_USER_MESSAGE
            assert source_messages[1]["tool_calls"][0]["id"] == "ec-1"
            assert source_messages[2]["content"] == messages[2]["content"]
            assert source_messages[3]["content"] == "中间结论"
            source_run = _get_run(websocket, 7, source_run_id)
            assert source_run["status"] == "completed"
            assert source_run["forked_from_run_id"] is None
            assert source_run["fork_event_sequence"] is None
            # 分叉点消息边界持久化在新 Run 上（运行库可查）。
            fork_run_detail = _get_run(websocket, 8, fork_run["id"])
            assert fork_run_detail["forked_from_run_id"] == source_run_id
            assert fork_run_detail["fork_event_sequence"] == fork_sequence
            assert fork_run_detail["fork_message_boundary"] == 3

    # 分叉点的工具在分叉 Run 中被重新执行（源 1 次 + 岔路 1 次）。
    assert echo.executions == 2


def _register_tool_for_test(
    client: TestClient,
    application: Application,
    tool: BaseTool,
) -> None:
    client.portal.call(lambda: application.tool_registry.register(tool))


def test_fork_without_instruction_uses_default_continuation(make_app) -> None:
    app, application, _ = make_app(
        responses=[
            _model_response(content="中间结论"),
            _model_response(content="岔路完成"),
        ]
    )
    with TestClient(app) as client:
        with client.websocket_connect("/rpc") as websocket:
            conversation_id = _create_conversation(websocket, 1)
            source_run_id, _ = _send_and_get_run_id(
                websocket, 2, conversation_id, SOURCE_USER_MESSAGE
            )
            _, events = _trace_run_and_events(websocket, 3, source_run_id)
            fork_sequence = _event_sequence_by_message_content(events, "中间结论")

            forked = _require_result(
                _rpc_call(
                    websocket,
                    4,
                    "run.fork",
                    {"run_id": source_run_id, "event_sequence": fork_sequence},
                )[0]
            )
            assert forked["run"]["status"] == "completed"

            # 未附指令：缺省续跑指令追加在截断历史之后。
            messages = _get_messages(websocket, 5, forked["conversation_id"])
            assert [m.get("content") for m in messages] == [
                SOURCE_USER_MESSAGE,
                "中间结论",
                DEFAULT_FORK_INSTRUCTION,
                "岔路完成",
            ]


# ---------------------------------------------------------------------------
# 分叉：血缘（运行库 + Trace 库，嵌套可追溯）
# ---------------------------------------------------------------------------


def test_fork_records_lineage_in_run_store_and_trace_store(make_app) -> None:
    app, application, _ = make_app(
        responses=[
            _model_response(content="源任务完成"),
            _model_response(content="岔路一号完成"),
            _model_response(content="岔路二号完成"),
        ]
    )
    with TestClient(app) as client:
        with client.websocket_connect("/rpc") as websocket:
            conversation_id = _create_conversation(websocket, 1)
            source_run_id, _ = _send_and_get_run_id(
                websocket, 2, conversation_id, SOURCE_USER_MESSAGE
            )
            _, source_events = _trace_run_and_events(websocket, 3, source_run_id)
            source_sequence = _event_sequence_by_message_content(
                source_events, "源任务完成"
            )

            fork1 = _require_result(
                _rpc_call(
                    websocket,
                    4,
                    "run.fork",
                    {"run_id": source_run_id, "event_sequence": source_sequence},
                )[0]
            )
            fork1_run_id = fork1["run"]["id"]
            _, fork1_events = _trace_run_and_events(websocket, 5, fork1_run_id)
            fork1_sequence = _event_sequence_by_message_content(
                fork1_events, "岔路一号完成"
            )

            # 嵌套分叉：分叉 Run 再分叉。
            fork2 = _require_result(
                _rpc_call(
                    websocket,
                    6,
                    "run.fork",
                    {"run_id": fork1_run_id, "event_sequence": fork1_sequence},
                )[0]
            )
            fork2_run_id = fork2["run"]["id"]

            # 运行库侧（run.get）：父 Run + 分叉点逐级可查。
            fork1_detail = _get_run(websocket, 7, fork1_run_id)
            assert fork1_detail["forked_from_run_id"] == source_run_id
            assert fork1_detail["fork_event_sequence"] == source_sequence
            fork2_detail = _get_run(websocket, 8, fork2_run_id)
            assert fork2_detail["forked_from_run_id"] == fork1_run_id
            assert fork2_detail["fork_event_sequence"] == fork1_sequence

            # Trace 库侧（trace.get）：冗余血缘一致可查。
            fork1_trace, _ = _trace_run_and_events(websocket, 9, fork1_run_id)
            assert fork1_trace["forked_from_run_id"] == source_run_id
            assert fork1_trace["fork_event_sequence"] == source_sequence
            fork2_trace, _ = _trace_run_and_events(websocket, 10, fork2_run_id)
            assert fork2_trace["forked_from_run_id"] == fork1_run_id
            assert fork2_trace["fork_event_sequence"] == fork1_sequence


def test_run_list_forked_from_filter(make_app) -> None:
    """run.list 按分叉父 Run 过滤：前端「某个 Run 的岔路」取数接缝。

    分叉 Run 挂在新会话里，conversation 过滤够不着；本测试经由 run.fork
    驱动全链路后，用 forked_from_run_id 找回全部直接子岔路（含分叉点），
    且不混入嵌套分叉或无关 Run。
    """

    app, _, _ = make_app(
        responses=[
            _model_response(content="源任务完成"),
            _model_response(content="岔路甲完成"),
            _model_response(content="岔路乙完成"),
        ]
    )
    with TestClient(app) as client:
        with client.websocket_connect("/rpc") as websocket:
            conversation_id = _create_conversation(websocket, 1)
            source_run_id, _ = _send_and_get_run_id(
                websocket, 2, conversation_id, SOURCE_USER_MESSAGE
            )
            _, source_events = _trace_run_and_events(websocket, 3, source_run_id)
            source_sequence = _event_sequence_by_message_content(
                source_events, "源任务完成"
            )

            fork1_run_id = _require_result(
                _rpc_call(
                    websocket,
                    4,
                    "run.fork",
                    {"run_id": source_run_id, "event_sequence": source_sequence},
                )[0]
            )["run"]["id"]
            _, fork1_events = _trace_run_and_events(websocket, 5, fork1_run_id)
            fork1_sequence = _event_sequence_by_message_content(
                fork1_events, "岔路甲完成"
            )
            fork2_run_id = _require_result(
                _rpc_call(
                    websocket,
                    6,
                    "run.fork",
                    {"run_id": source_run_id, "event_sequence": source_sequence},
                )[0]
            )["run"]["id"]
            nested_run_id = _require_result(
                _rpc_call(
                    websocket,
                    7,
                    "run.fork",
                    {"run_id": fork1_run_id, "event_sequence": fork1_sequence},
                )[0]
            )["run"]["id"]

            forks = _require_result(
                _rpc_call(
                    websocket,
                    8,
                    "run.list",
                    {"forked_from_run_id": source_run_id},
                )[0]
            )["runs"]
            assert {item["id"] for item in forks} == {fork1_run_id, fork2_run_id}
            by_id = {item["id"]: item for item in forks}
            assert (
                by_id[fork1_run_id]["fork_event_sequence"] == source_sequence
            )
            # 嵌套分叉不在直接子岔路里；以岔路为父能单独查到。
            nested = _require_result(
                _rpc_call(
                    websocket,
                    9,
                    "run.list",
                    {"forked_from_run_id": fork1_run_id},
                )[0]
            )["runs"]
            assert {item["id"] for item in nested} == {nested_run_id}

            # 参数校验：非字符串报 INVALID_PARAMS。
            error = _rpc_call(
                websocket,
                10,
                "run.list",
                {"forked_from_run_id": 42},
            )[0]
            assert error["error"]["code"] == -32602


# ---------------------------------------------------------------------------
# 分叉：任意终态 Run
# ---------------------------------------------------------------------------


def _wait_for_adapter_started(adapter: Any) -> None:
    for _ in range(300):
        if adapter.started.is_set():
            return
        time.sleep(0.01)
    raise AssertionError("阻塞模型未被调用")


def _start_background_send(
    websocket: Any,
    conversation_id: str,
) -> None:
    websocket.send_text(
        _rpc_request(
            100,
            "conversation.send",
            {"conversation_id": conversation_id, "content": SOURCE_USER_MESSAGE},
        )
    )


def _drain_run_started(websocket: Any) -> str:
    message = _drain_until(
        websocket,
        lambda msg: (
            msg.get("method") == "agent.event"
            and msg["params"].get("type") == "agent_started"
        ),
    )
    return message["params"]["run_id"]


@pytest.mark.parametrize("kind", ["failed", "cancelled", "interrupted"])
def test_fork_from_any_terminal_run(make_app, kind: str) -> None:
    if kind == "failed":
        app, application, adapters = make_app(
            responses=[RuntimeError("boom"), _model_response("岔路完成")]
        )
    else:
        app, application, adapters = make_app(blocking=True)
    with TestClient(app) as client:
        with client.websocket_connect("/rpc") as websocket:
            conversation_id = _create_conversation(websocket, 1)
            if kind == "failed":
                response = _rpc_call(
                    websocket,
                    2,
                    "conversation.send",
                    {
                        "conversation_id": conversation_id,
                        "content": SOURCE_USER_MESSAGE,
                    },
                )[0]
                source_run_id = _require_result(response)["run"]["id"]
                assert _require_result(response)["run"]["status"] == "failed"
            else:
                _start_background_send(websocket, conversation_id)
                _wait_for_adapter_started(adapters["fake"])
                source_run_id = _drain_run_started(websocket)
                method = "run.cancel" if kind == "cancelled" else "run.interrupt"
                result = _require_result(
                    _rpc_call(websocket, 3, method, {"run_id": source_run_id})[0]
                )
                assert result["run"]["status"] == kind

            _, events = _trace_run_and_events(websocket, 4, source_run_id)
            agent_started = next(
                e for e in events if e["type"] == "agent_started"
            )

            forked = _require_result(
                _rpc_call(
                    websocket,
                    5,
                    "run.fork",
                    {
                        "run_id": source_run_id,
                        "event_sequence": agent_started["sequence"],
                    },
                )[0]
            )
            fork_run = forked["run"]
            assert fork_run["status"] == "completed"
            assert fork_run["forked_from_run_id"] == source_run_id
            # 分叉点早于源 Run 第一条产物消息：截断历史为空，
            # 新 Run 重发源 Run 的原始输入，等价于整条重跑。
            assert fork_run["fork_message_boundary"] == 0
            messages = _get_messages(websocket, 6, forked["conversation_id"])
            assert [m.get("content") for m in messages] == [
                SOURCE_USER_MESSAGE,
                "岔路完成",
            ]


# ---------------------------------------------------------------------------
# 分叉：provider / model 覆盖（不改全局配置）
# ---------------------------------------------------------------------------


def test_fork_provider_model_override_resolved_per_run(make_app) -> None:
    fake_adapter = EchoRequestModelAdapter(
        ProviderConfig(
            provider="fake",
            model="fake-model",
            api_key=SecretStr("offline-test-key"),
            api_style=ApiStyle.CHAT_COMPLETIONS,
        ),
        content="源任务完成",
    )
    fake2_adapter = EchoRequestModelAdapter(
        ProviderConfig(
            provider="fake2",
            model="fake2-default-model",
            api_key=SecretStr("offline-test-key"),
            api_style=ApiStyle.CHAT_COMPLETIONS,
        ),
        content="岔路完成",
    )
    app, application, _ = make_app(
        adapters={"fake": fake_adapter, "fake2": fake2_adapter}
    )
    with TestClient(app) as client:
        with client.websocket_connect("/rpc") as websocket:
            conversation_id = _create_conversation(websocket, 1)
            source_run_id, _ = _send_and_get_run_id(
                websocket, 2, conversation_id, SOURCE_USER_MESSAGE
            )
            _, source_events = _trace_run_and_events(websocket, 3, source_run_id)
            source_sequence = _event_sequence_by_message_content(
                source_events, "源任务完成"
            )

            # provider + model 双覆盖。
            forked = _require_result(
                _rpc_call(
                    websocket,
                    4,
                    "run.fork",
                    {
                        "run_id": source_run_id,
                        "event_sequence": source_sequence,
                        "provider": "fake2",
                        "model": "other-model",
                    },
                )[0]
            )
            fork_run_id = forked["run"]["id"]
            assert forked["run"]["status"] == "completed"

            fork_trace, fork_events = _trace_run_and_events(
                websocket, 5, fork_run_id
            )
            assert fork_trace["provider"] == "fake2"
            assert fork_trace["model"] == "other-model"
            # agent_started 事件携带的 provider/model 来自按启动参数解析的
            # Runtime（而非响应负载），证明覆盖在该 Run 的执行入口生效。
            started = next(e for e in fork_events if e["type"] == "agent_started")
            assert started["provider"] == "fake2"
            assert started["model"] == "other-model"

            # 只覆盖 model：provider 沿用应用默认（fake），模型解析为覆盖值。
            forked2 = _require_result(
                _rpc_call(
                    websocket,
                    6,
                    "run.fork",
                    {
                        "run_id": source_run_id,
                        "event_sequence": source_sequence,
                        "model": "only-model",
                    },
                )[0]
            )
            fork2_trace, _ = _trace_run_and_events(
                websocket, 7, forked2["run"]["id"]
            )
            assert fork2_trace["provider"] == "fake"
            assert fork2_trace["model"] == "only-model"

            # 全局配置不受分叉覆盖影响。
            info = _require_result(_rpc_call(websocket, 8, "system.info")[0])
            assert info["provider"] == "fake"
            assert info["model"] == "fake-model"


# ---------------------------------------------------------------------------
# 分叉：用量独立入账
# ---------------------------------------------------------------------------


def test_fork_usage_accounted_independently(make_app) -> None:
    app, application, _ = make_app(
        responses=[
            _model_response(tool_calls=(_tool_call("ec-1", 1),)),
            _model_response(tool_calls=(_tool_call("ec-2", 2),)),
            _model_response(content="源任务完成"),
            _model_response(content="岔路完成"),
        ]
    )
    with TestClient(app) as client:
        with client.websocket_connect("/rpc") as websocket:
            conversation_id = _create_conversation(websocket, 1)
            source_run_id, _ = _send_and_get_run_id(
                websocket, 2, conversation_id, SOURCE_USER_MESSAGE
            )
            source_trace_result = _require_result(
                _rpc_call(websocket, 3, "trace.get", {"run_id": source_run_id})[0]
            )
            source_events = source_trace_result["events"]
            # 源 Run：3 次模型调用，每次 10/5/15。
            source_usage = source_trace_result["usage"]
            assert source_usage["main_agent"]["model_calls"] == 3
            assert source_usage["provider_total"]["total_tokens"] == 45

            fork_sequence = next(
                e["sequence"]
                for e in source_events
                if e["type"] == "tool_completed"
                and e["tool_result"]["tool_call_id"] == "ec-2"
            )
            forked = _require_result(
                _rpc_call(
                    websocket,
                    4,
                    "run.fork",
                    {"run_id": source_run_id, "event_sequence": fork_sequence},
                )[0]
            )
            fork_run_id = forked["run"]["id"]
            assert forked["run"]["status"] == "completed"

            # 分叉 Run：只记自己那次模型调用的用量。
            fork_result = _require_result(
                _rpc_call(websocket, 5, "trace.get", {"run_id": fork_run_id})[0]
            )
            fork_usage = fork_result["usage"]
            assert fork_usage["main_agent"]["model_calls"] == 1
            assert fork_usage["provider_total"]["input_tokens"] == 10
            assert fork_usage["provider_total"]["total_tokens"] == 15

            # 源 Run 账本不被分叉污染。
            source_after = _require_result(
                _rpc_call(websocket, 6, "trace.get", {"run_id": source_run_id})[0]
            )["usage"]
            assert source_after["main_agent"]["model_calls"] == 3
            assert source_after["provider_total"]["total_tokens"] == 45


# ---------------------------------------------------------------------------
# 分叉：审批照常走、不继承会话内放行规则
# ---------------------------------------------------------------------------


def test_fork_tool_approval_not_inherited_from_source_conversation(make_app) -> None:
    probe = ApprovalProbeTool()
    app, application, _ = make_app(
        responses=[
            _model_response(tool_calls=(_approval_call("ap-1", 7),)),
            _model_response(content="源任务完成"),
            # 分叉 Run：同样的危险调用再次出现。
            _model_response(tool_calls=(_approval_call("ap-2", 7),)),
            _model_response(content="岔路完成"),
        ]
    )
    with TestClient(app) as client:
        with client.websocket_connect("/rpc") as websocket:
            _register_tool_for_test(client, application, probe)
            conversation_id = _create_conversation(websocket, 1)
            # 源会话内预置 approval_probe 的会话级放行规则：
            # 源 Run 的相同调用自动放行；分叉 Run 不得继承。
            client.portal.call(
                lambda: application.rule_store.add(
                    build_safe_rule(
                        tool_name="approval_probe",
                        arguments={"value": 7},
                        scope=ApprovalScope.CONVERSATION,
                        scope_id=conversation_id,
                    )
                )
            )
            source_run_id, _ = _send_and_get_run_id(
                websocket, 2, conversation_id, SOURCE_USER_MESSAGE
            )
            # 规则命中：源 Run 无审批直接执行。
            assert probe.executions == 1

            _, source_events = _trace_run_and_events(websocket, 3, source_run_id)
            fork_sequence = _event_sequence_by_message_content(
                source_events, "源任务完成"
            )

            # 分叉会阻塞在审批上：先发请求，再等 approval.required。
            websocket.send_text(
                _rpc_request(
                    4,
                    "run.fork",
                    {
                        "run_id": source_run_id,
                        "event_sequence": fork_sequence,
                    },
                )
            )
            required = _drain_until(
                websocket,
                lambda msg: msg.get("method") == "approval.required",
            )
            approval = required["params"]["approval"]
            assert approval["tool_name"] == "approval_probe"
            assert approval["status"] == "pending"
            # 审批挂在新会话（分叉副本）之下，而不是源会话。
            assert approval["conversation_id"] != conversation_id
            assert approval["run_id"] is not None

            # 拒绝审批：分叉 Run 的工具不执行。
            deny_response, _ = _rpc_call(
                websocket, 5, "approval.deny", {"approval_id": approval["id"]}
            )
            assert _require_result(deny_response)["approval"]["status"] == "denied"

            forked = _require_result(_drain_until(
                websocket, lambda msg: msg.get("id") == 4
            ))
            assert forked["run"]["status"] == "completed"
            # 分叉 Run 未继承放行规则：危险工具没有被执行。
            assert probe.executions == 1


# ---------------------------------------------------------------------------
# 分叉：参数与状态校验
# ---------------------------------------------------------------------------


def test_fork_validations(make_app) -> None:
    app, application, _ = make_app(
        responses=[_model_response(content="源任务完成")]
    )
    with TestClient(app) as client:
        with client.websocket_connect("/rpc") as websocket:
            # 源 Run 不存在。
            message, _ = _rpc_call(
                websocket, 1, "run.fork", {"run_id": "nonexistent", "event_sequence": 0}
            )
            assert message["error"]["code"] == -32000  # RESOURCE_NOT_FOUND

            conversation_id = _create_conversation(websocket, 2)
            source_run_id, _ = _send_and_get_run_id(
                websocket, 3, conversation_id, SOURCE_USER_MESSAGE
            )

            # 分叉点事件序列号不存在于源 Run 的 Trace。
            message, _ = _rpc_call(
                websocket,
                4,
                "run.fork",
                {"run_id": source_run_id, "event_sequence": 99999},
            )
            assert message["error"]["code"] == -32001  # INVALID_STATE

            # event_sequence 非法。
            message, _ = _rpc_call(
                websocket,
                5,
                "run.fork",
                {"run_id": source_run_id, "event_sequence": -1},
            )
            assert message["error"]["code"] == -32602  # INVALID_PARAMS

    # RUNNING 的 Run 不能分叉：独立应用 + 阻塞模型制造 RUNNING 状态。
    blocking_app, blocking_application, blocking_adapters = make_app(blocking=True)
    with TestClient(blocking_app) as client:
        with client.websocket_connect("/rpc") as websocket:
            conversation_id = _create_conversation(websocket, 1)
            _start_background_send(websocket, conversation_id)
            _wait_for_adapter_started(blocking_adapters["fake"])
            running_run_id = _drain_run_started(websocket)
            message, _ = _rpc_call(
                websocket,
                2,
                "run.fork",
                {"run_id": running_run_id, "event_sequence": 0},
            )
            assert message["error"]["code"] == -32001
            # 清理：取消阻塞中的 Run。
            result = _require_result(
                _rpc_call(websocket, 3, "run.cancel", {"run_id": running_run_id})[0]
            )
            assert result["run"]["status"] == "cancelled"


# ---------------------------------------------------------------------------
# 分叉：滚动摘要基于截断后的历史重建
# ---------------------------------------------------------------------------


def test_fork_summary_rebuilt_from_truncated_history(make_app) -> None:
    app, application, _ = make_app(
        responses=[
            _model_response(content="中间结论"),
            _model_response(content="源任务完成"),
            _model_response(content="岔路完成"),
        ]
    )
    with TestClient(app) as client:
        with client.websocket_connect("/rpc") as websocket:
            conversation_id = _create_conversation(websocket, 1)
            source_run_id, _ = _send_and_get_run_id(
                websocket, 2, conversation_id, SOURCE_USER_MESSAGE
            )
            _, events = _trace_run_and_events(websocket, 3, source_run_id)
            fork_sequence = _event_sequence_by_message_content(events, "中间结论")

            def seed_summary(covered: int) -> None:
                client.portal.call(
                    lambda: application.summary_store.save(
                        conversation_id,
                        ConversationSummaryState(
                            summary=RollingConversationSummary(
                                current_objective="源目标"
                            ),
                            covered_message_count=covered,
                        ),
                    )
                )

            # 源摘要覆盖前缀仍在截断范围内：原样沿用（不含未来内容）。
            seed_summary(covered=1)
            forked = _require_result(
                _rpc_call(
                    websocket,
                    4,
                    "run.fork",
                    {"run_id": source_run_id, "event_sequence": fork_sequence},
                )[0]
            )
            fork_conversation_id = forked["conversation_id"]
            fork_summary = client.portal.call(
                lambda: application.summary_store.load(fork_conversation_id)
            )
            assert fork_summary is not None
            assert (
                fork_summary.summary.current_objective == "源目标"
            )
            assert fork_summary.covered_message_count == 1

            # 源摘要覆盖到分叉点之后：不得带入“未来”，新会话摘要重置为空
            # （由后续常规摘要链路按需重建）。
            seed_summary(covered=99)
            forked2 = _require_result(
                _rpc_call(
                    websocket,
                    5,
                    "run.fork",
                    {"run_id": source_run_id, "event_sequence": fork_sequence},
                )[0]
            )
            fork2_summary = client.portal.call(
                lambda: application.summary_store.load(
                    forked2["conversation_id"]
                )
            )
            assert fork2_summary is None

            # 源会话的摘要不受分叉影响。
            source_summary = client.portal.call(
                lambda: application.summary_store.load(conversation_id)
            )
            assert source_summary is not None
            assert source_summary.covered_message_count == 99
