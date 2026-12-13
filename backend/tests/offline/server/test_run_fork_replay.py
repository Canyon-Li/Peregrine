"""run.fork mode="replay"（重放）RPC 离线测试（全部用离线假模型）。

唯一新接缝是分叉 RPC 入口：测试经由 run.fork 驱动全链路，断言工单 04
验收清单的外部行为：

- mode 参数泾渭分明："restart"（默认，行为不变）与 "replay"；
- 重放模式下分叉点之后的工具结果沿用历史，不重新执行任何工具（含需审批
  的工具，也不触发审批）；
- 模型接收的请求与存档逐字一致——换模型重放时两个模型拿到相同输入；
- 重放 Run 用量独立入账、血缘照常记录；
- 模型偏离源轨迹（存档走完仍要调用工具）时重放诚实终止并说明。
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr

from app.application import Application
from app.conversation.fork import DEFAULT_REPLAY_INSTRUCTION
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
from app.request_archive.models import ModelRequestArchive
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


class ScriptedFakeAdapter(ModelAdapter):
    """按脚本顺序返回响应的离线适配器（源 Run 与重放共用一个脚本队列）。"""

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


def _provider_config(
    provider: str = "fake",
    model: str = "fake-model",
) -> ProviderConfig:
    return ProviderConfig(
        provider=provider,
        model=model,
        api_key=SecretStr("offline-test-key"),
        api_style=ApiStyle.CHAT_COMPLETIONS,
    )


@pytest.fixture
def make_app(tmp_path):
    """构造可注入假模型 registry 的 Application + Host app。"""

    def build(
        *,
        responses: Sequence[ModelResponse | Exception] | None = None,
        adapters: dict[str, ModelAdapter] | None = None,
    ) -> tuple[Any, Application, dict[str, ModelAdapter]]:
        if adapters is None:
            adapter: ModelAdapter = ScriptedFakeAdapter(
                _provider_config(),
                responses if responses is not None else [],
            )
            adapters = {"fake": adapter}
        registry = ModelAdapterRegistry(ModelSettings(_env_file=None))
        for name, adapter in adapters.items():
            registry.register(
                name, lambda _config, a=adapter: a, config=_provider_config()
            )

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


def _tool_completed_sequence(
    events: list[dict[str, Any]],
    tool_call_id: str,
) -> int:
    return next(
        event["sequence"]
        for event in events
        if event["type"] == "tool_completed"
        and event["tool_result"]["tool_call_id"] == tool_call_id
    )


def _register_tool(
    client: TestClient,
    application: Application,
    tool: BaseTool,
) -> None:
    client.portal.call(lambda: application.tool_registry.register(tool))


def _load_archives(
    client: TestClient,
    application: Application,
    run_id: str,
) -> tuple[ModelRequestArchive, ...]:
    return client.portal.call(
        lambda: application.request_archive_store.list_for_run(run_id)
    )


def _assert_verbatim(
    request: Any,
    archive: ModelRequestArchive,
    *,
    expected_model: str | None = None,
) -> None:
    """断言假模型收到的请求与存档逐字一致（model_dump 相等）。"""

    assert [m.model_dump(mode="json") for m in request.messages] == [
        m.model_dump(mode="json") for m in archive.messages
    ]
    assert request.messages == archive.messages
    assert request.tools == archive.tools
    assert [t.model_dump(mode="json") for t in request.tools] == [
        t.model_dump(mode="json") for t in archive.tools
    ]
    assert request.max_output_tokens == archive.max_output_tokens
    if expected_model is not None:
        assert request.model == expected_model


# ---------------------------------------------------------------------------
# 重放：逐字一致 + 零工具执行 + 用量独立 + 血缘照常
# ---------------------------------------------------------------------------


def test_replay_walks_archives_verbatim_without_executing_tools(make_app) -> None:
    echo = EchoProbeTool()
    app, application, adapters = make_app(
        responses=[
            # 源 Run：两步工具 + 最终回答（探测工具被执行 2 次）。
            _model_response(tool_calls=(_tool_call("ec-1", 1),)),
            _model_response(tool_calls=(_tool_call("ec-2", 2),)),
            _model_response(content="源任务完成"),
            # 重放 Run：同样的两步工具 + 不同的最终回答。
            _model_response(tool_calls=(_tool_call("rp-1", 1),)),
            _model_response(tool_calls=(_tool_call("rp-2", 2),)),
            _model_response(content="重放答案"),
        ]
    )
    fake_adapter = adapters["fake"]
    with TestClient(app) as client:
        with client.websocket_connect("/rpc") as websocket:
            _register_tool(client, application, echo)
            conversation_id = _create_conversation(websocket, 1)
            source_run_id = _send_and_get_run_id(
                websocket, 2, conversation_id, SOURCE_USER_MESSAGE
            )
            assert echo.executions == 2
            _, source_events = _trace_run_and_events(websocket, 3, source_run_id)
            fork_sequence = next(
                event["sequence"]
                for event in source_events
                if event["type"] == "agent_started"
            )
            archives = _load_archives(client, application, source_run_id)
            assert [archive.sequence for archive in archives] == [1, 2, 3]

            forked = _require_result(
                _rpc_call(
                    websocket,
                    4,
                    "run.fork",
                    {
                        "run_id": source_run_id,
                        "event_sequence": fork_sequence,
                        "mode": "replay",
                    },
                )[0]
            )
            # 接口契约：mode 显式回显。
            assert forked["mode"] == "replay"
            assert forked["forked_from_run_id"] == source_run_id
            fork_run = forked["run"]
            assert fork_run["status"] == "completed"
            fork_run_id = fork_run["id"]
            fork_conversation_id = forked["conversation_id"]
            assert fork_conversation_id != conversation_id

            # 逐字一致：重放期间假模型收到的每个请求 == 源 Run 对应存档。
            assert len(fake_adapter.requests) == 6
            replay_requests = fake_adapter.requests[3:]
            for replay_request, archive in zip(
                replay_requests, archives, strict=True
            ):
                _assert_verbatim(
                    replay_request,
                    archive,
                    expected_model="fake-model",
                )

            # 零副作用：重放期间探测工具一次都没有再执行。
            assert echo.executions == 2
            # 重放 Run 不再落盘自己的存档（输入本身就是源存档，避免冗余）。
            assert _load_archives(client, application, fork_run_id) == ()

            # 重放会话：截断前缀为空（分叉点在一切产物之前）+ 重放轨迹。
            messages = _get_messages(websocket, 5, fork_conversation_id)
            assert [m["role"] for m in messages] == [
                "user",
                "assistant",
                "tool",
                "assistant",
                "tool",
                "assistant",
            ]
            assert messages[0]["content"] == SOURCE_USER_MESSAGE
            assert messages[1]["tool_calls"][0]["id"] == "rp-1"
            # 注入的是源历史结果，配对到重放响应自己的 call_id。
            assert messages[2]["tool_call_id"] == "rp-1"
            assert json.loads(messages[2]["content"])["output"] == "echo-1"
            assert json.loads(messages[2]["content"])["success"] is True
            assert messages[4]["tool_call_id"] == "rp-2"
            assert json.loads(messages[4]["content"])["output"] == "echo-2"
            assert messages[5]["content"] == "重放答案"

            # Trace：没有 tool_started（无任何执行痕迹），注入结果以
            # tool_completed 呈现；用量独立入账。
            _, fork_events = _trace_run_and_events(websocket, 6, fork_run_id)
            assert not any(e["type"] == "tool_started" for e in fork_events)
            assert (
                sum(1 for e in fork_events if e["type"] == "tool_completed")
                == 2
            )
            fork_trace, _ = _trace_run_and_events(websocket, 7, fork_run_id)
            assert fork_trace["provider"] == "fake"
            assert fork_trace["model"] == "fake-model"
            fork_usage = _require_result(
                _rpc_call(websocket, 8, "trace.get", {"run_id": fork_run_id})[0]
            )["usage"]
            assert fork_usage["main_agent"]["model_calls"] == 3
            assert fork_usage["provider_total"]["total_tokens"] == 45

            # 血缘照常（运行库 + Trace 库两侧）。
            fork_run_detail = _get_run(websocket, 9, fork_run_id)
            assert fork_run_detail["forked_from_run_id"] == source_run_id
            assert fork_run_detail["fork_event_sequence"] == fork_sequence
            fork_trace_row, _ = _trace_run_and_events(websocket, 10, fork_run_id)
            assert fork_trace_row["forked_from_run_id"] == source_run_id

            # 源 Run 账本不被重放污染。
            source_usage = _require_result(
                _rpc_call(websocket, 11, "trace.get", {"run_id": source_run_id})[0]
            )["usage"]
            assert source_usage["main_agent"]["model_calls"] == 3
            assert source_usage["provider_total"]["total_tokens"] == 45


# ---------------------------------------------------------------------------
# 重放：换模型做零副作用的受控对比（两个模型拿到相同输入）
# ---------------------------------------------------------------------------


def test_replay_with_model_override_feeds_identical_inputs(make_app) -> None:
    echo = EchoProbeTool()
    fake_adapter = ScriptedFakeAdapter(
        _provider_config("fake", "fake-model"),
        [
            _model_response(tool_calls=(_tool_call("ec-1", 1),)),
            _model_response(content="源任务完成"),
        ],
    )
    fake2_adapter = ScriptedFakeAdapter(
        _provider_config("fake2", "fake2-default-model"),
        [
            _model_response(
                content="模型二的答案",
                provider="fake2",
                model="fake2-override",
            )
        ],
    )
    app, application, _ = make_app(
        adapters={"fake": fake_adapter, "fake2": fake2_adapter}
    )
    with TestClient(app) as client:
        with client.websocket_connect("/rpc") as websocket:
            _register_tool(client, application, echo)
            conversation_id = _create_conversation(websocket, 1)
            source_run_id = _send_and_get_run_id(
                websocket, 2, conversation_id, SOURCE_USER_MESSAGE
            )
            _, source_events = _trace_run_and_events(websocket, 3, source_run_id)
            # 分叉点：第一个工具结果之后 → 重放从存档第 2 步开始。
            fork_sequence = _tool_completed_sequence(source_events, "ec-1")
            archives = _load_archives(client, application, source_run_id)
            assert len(archives) == 2

            forked = _require_result(
                _rpc_call(
                    websocket,
                    4,
                    "run.fork",
                    {
                        "run_id": source_run_id,
                        "event_sequence": fork_sequence,
                        "mode": "replay",
                        "provider": "fake2",
                        "model": "fake2-override",
                    },
                )[0]
            )
            assert forked["mode"] == "replay"
            fork_run_id = forked["run"]["id"]
            assert forked["run"]["status"] == "completed"

            # 换模型重放：fake2 收到的输入与存档逐字一致；fake 未被再调用。
            assert len(fake2_adapter.requests) == 1
            _assert_verbatim(
                fake2_adapter.requests[0],
                archives[1],
                expected_model="fake2-override",
            )
            assert len(fake_adapter.requests) == 2

            # 按启动参数解析模型覆盖：Trace 侧可查，不改全局配置。
            fork_trace, _ = _trace_run_and_events(websocket, 5, fork_run_id)
            assert fork_trace["provider"] == "fake2"
            assert fork_trace["model"] == "fake2-override"
            info = _require_result(_rpc_call(websocket, 6, "system.info")[0])
            assert info["provider"] == "fake"
            assert info["model"] == "fake-model"

            # 零副作用 + 最终答案是重放模型的回答。
            assert echo.executions == 1
            messages = _get_messages(websocket, 7, forked["conversation_id"])
            assert [m["role"] for m in messages] == [
                "user",
                "assistant",
                "tool",
                "user",
                "assistant",
            ]
            assert messages[0]["content"] == SOURCE_USER_MESSAGE
            assert json.loads(messages[2]["content"])["output"] == "echo-1"
            assert messages[3]["content"] == DEFAULT_REPLAY_INSTRUCTION
            assert messages[4]["content"] == "模型二的答案"


# ---------------------------------------------------------------------------
# 重放：分叉点推导与「重来」的协议安全边界一致
# ---------------------------------------------------------------------------


def test_replay_start_step_follows_protocol_safe_boundary(make_app) -> None:
    echo = EchoProbeTool()
    app, application, adapters = make_app(
        responses=[
            # 源 Run 第 1 步发起两个工具调用；分叉点落在工具轮中间
            # （ec-1 已完成、ec-1b 未完成）→ 与「重来」一致：整个第 1 步
            # 重新作答（重放从存档第 1 步开始，而不是第 2 步）。
            _model_response(
                tool_calls=(_tool_call("ec-1", 1), _tool_call("ec-1b", 11))
            ),
            _model_response(content="源任务完成"),
            # 重放：一步直接给出最终回答。
            _model_response(content="重放答案"),
        ]
    )
    fake_adapter = adapters["fake"]
    with TestClient(app) as client:
        with client.websocket_connect("/rpc") as websocket:
            _register_tool(client, application, echo)
            conversation_id = _create_conversation(websocket, 1)
            source_run_id = _send_and_get_run_id(
                websocket, 2, conversation_id, SOURCE_USER_MESSAGE
            )
            _, source_events = _trace_run_and_events(websocket, 3, source_run_id)
            fork_sequence = _tool_completed_sequence(source_events, "ec-1")
            archives = _load_archives(client, application, source_run_id)
            assert [archive.sequence for archive in archives] == [1, 2]

            forked = _require_result(
                _rpc_call(
                    websocket,
                    4,
                    "run.fork",
                    {
                        "run_id": source_run_id,
                        "event_sequence": fork_sequence,
                        "mode": "replay",
                    },
                )[0]
            )
            assert forked["run"]["status"] == "completed"

            # 第一个重放请求 == 存档第 1 步（不是第 2 步）。
            assert len(fake_adapter.requests) == 3
            _assert_verbatim(
                fake_adapter.requests[2], archives[0], expected_model="fake-model"
            )
            assert echo.executions == 2
            messages = _get_messages(websocket, 5, forked["conversation_id"])
            assert messages[-1]["content"] == "重放答案"


# ---------------------------------------------------------------------------
# 重放：偏离源轨迹 → 诚实终止并说明（不降级为会执行工具的模式）
# ---------------------------------------------------------------------------


def test_replay_terminates_when_archived_trajectory_exhausted(make_app) -> None:
    echo = EchoProbeTool()
    app, application, adapters = make_app(
        responses=[
            # 源 Run：一步工具 + 最终回答（存档共 2 步）。
            _model_response(tool_calls=(_tool_call("ec-1", 1),)),
            _model_response(content="源任务完成"),
            # 重放：第 1 步复现源调用（沿用结果）；存档走完后模型仍发起
            # 工具调用 → 重放终止并说明。
            _model_response(tool_calls=(_tool_call("rp-1", 1),)),
            _model_response(tool_calls=(_tool_call("rp-2", 99),)),
        ]
    )
    with TestClient(app) as client:
        with client.websocket_connect("/rpc") as websocket:
            _register_tool(client, application, echo)
            conversation_id = _create_conversation(websocket, 1)
            source_run_id = _send_and_get_run_id(
                websocket, 2, conversation_id, SOURCE_USER_MESSAGE
            )
            _, source_events = _trace_run_and_events(websocket, 3, source_run_id)
            fork_sequence = next(
                event["sequence"]
                for event in source_events
                if event["type"] == "agent_started"
            )

            forked = _require_result(
                _rpc_call(
                    websocket,
                    4,
                    "run.fork",
                    {
                        "run_id": source_run_id,
                        "event_sequence": fork_sequence,
                        "mode": "replay",
                    },
                )[0]
            )
            # Run 正常完结（COMPLETED），最终消息说明重放走完存档轨迹。
            fork_result = forked["result"]
            assert forked["run"]["status"] == "completed"
            assert "重放走完存档轨迹" in fork_result["final_message"]["content"]
            assert "重来" in fork_result["final_message"]["content"]

            # 匹配的调用沿用源结果；偏离源轨迹的调用注入“未沿用”错误结果，
            # 且从不执行工具。
            assert echo.executions == 1
            messages = _get_messages(websocket, 5, forked["conversation_id"])
            assert [m["role"] for m in messages] == [
                "user",
                "assistant",
                "tool",
                "assistant",
                "tool",
                "assistant",
            ]
            matched = json.loads(messages[2]["content"])
            assert matched["output"] == "echo-1"
            assert matched["success"] is True
            unmatched = json.loads(messages[4]["content"])
            assert unmatched["success"] is False
            assert "源轨迹" in unmatched["error"]
            assert messages[5]["content"] == fork_result["final_message"]["content"]


# ---------------------------------------------------------------------------
# 重放：审批档位工具的结果沿用历史，不触发审批、不执行
# ---------------------------------------------------------------------------


def test_replay_injects_approval_gated_results_without_approval(make_app) -> None:
    probe = ApprovalProbeTool()
    app, application, _ = make_app(
        responses=[
            _model_response(tool_calls=(_approval_call("ap-1", 7),)),
            _model_response(content="源任务完成"),
            _model_response(tool_calls=(_approval_call("ap-2", 7),)),
            _model_response(content="重放答案"),
        ]
    )
    with TestClient(app) as client:
        with client.websocket_connect("/rpc") as websocket:
            _register_tool(client, application, probe)
            conversation_id = _create_conversation(websocket, 1)
            # 源会话内预置会话级放行规则：源 Run 的相同调用自动放行。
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
            source_run_id = _send_and_get_run_id(
                websocket, 2, conversation_id, SOURCE_USER_MESSAGE
            )
            assert probe.executions == 1
            _, source_events = _trace_run_and_events(websocket, 3, source_run_id)
            fork_sequence = next(
                event["sequence"]
                for event in source_events
                if event["type"] == "agent_started"
            )

            # 重放分叉直接完成：没有审批挂起（无执行即无审批），工具未执行。
            forked = _require_result(
                _rpc_call(
                    websocket,
                    4,
                    "run.fork",
                    {
                        "run_id": source_run_id,
                        "event_sequence": fork_sequence,
                        "mode": "replay",
                    },
                )[0]
            )
            assert forked["run"]["status"] == "completed"
            assert probe.executions == 1

            messages = _get_messages(websocket, 5, forked["conversation_id"])
            assert messages[1]["tool_calls"][0]["id"] == "ap-2"
            assert messages[2]["tool_call_id"] == "ap-2"
            injected = json.loads(messages[2]["content"])
            assert injected["output"] == "probe-7"
            assert injected["success"] is True
            assert messages[3]["content"] == "重放答案"


# ---------------------------------------------------------------------------
# 重放：参数校验 + 不带 mode 的旧调用行为不变（restart）
# ---------------------------------------------------------------------------


def test_replay_validations(make_app) -> None:
    app, application, _ = make_app(
        responses=[
            _model_response(tool_calls=(_tool_call("ec-1", 1),)),
            _model_response(content="源任务完成"),
        ]
    )
    with TestClient(app) as client:
        with client.websocket_connect("/rpc") as websocket:
            conversation_id = _create_conversation(websocket, 1)
            source_run_id = _send_and_get_run_id(
                websocket, 2, conversation_id, SOURCE_USER_MESSAGE
            )
            _, source_events = _trace_run_and_events(websocket, 3, source_run_id)
            final_sequence = _event_sequence_by_message_content(
                source_events, "源任务完成"
            )

            # mode 非法。
            message, _ = _rpc_call(
                websocket,
                4,
                "run.fork",
                {
                    "run_id": source_run_id,
                    "event_sequence": final_sequence,
                    "mode": "bogus",
                },
            )
            assert message["error"]["code"] == -32602

            # replay 与 instruction 互斥（逐字一致是硬约束）。
            message, _ = _rpc_call(
                websocket,
                5,
                "run.fork",
                {
                    "run_id": source_run_id,
                    "event_sequence": final_sequence,
                    "mode": "replay",
                    "instruction": "换个思路",
                },
            )
            assert message["error"]["code"] == -32602

            # 分叉点之后没有可重放的存档步（分叉点在最后一条产物消息上）。
            message, _ = _rpc_call(
                websocket,
                6,
                "run.fork",
                {
                    "run_id": source_run_id,
                    "event_sequence": final_sequence,
                    "mode": "replay",
                },
            )
            assert message["error"]["code"] == -32001
            assert "replay" in message["error"]["message"]


def test_fork_without_mode_keeps_restart_semantics(make_app) -> None:
    echo = EchoProbeTool()
    app, application, _ = make_app(
        responses=[
            _model_response(tool_calls=(_tool_call("ec-1", 1),)),
            _model_response(content="源任务完成"),
            # 不带 mode 的分叉（restart）：工具重新执行。
            _model_response(tool_calls=(_tool_call("ec-9", 9),)),
            _model_response(content="岔路完成"),
        ]
    )
    with TestClient(app) as client:
        with client.websocket_connect("/rpc") as websocket:
            _register_tool(client, application, echo)
            conversation_id = _create_conversation(websocket, 1)
            source_run_id = _send_and_get_run_id(
                websocket, 2, conversation_id, SOURCE_USER_MESSAGE
            )
            _, source_events = _trace_run_and_events(websocket, 3, source_run_id)
            fork_sequence = _tool_completed_sequence(source_events, "ec-1")

            forked = _require_result(
                _rpc_call(
                    websocket,
                    4,
                    "run.fork",
                    {
                        "run_id": source_run_id,
                        "event_sequence": fork_sequence,
                    },
                )[0]
            )
            # 向后兼容：不带 mode 的调用行为与之前完全一致（默认 restart），
            # 只是响应里显式回显 mode。
            assert forked["mode"] == "restart"
            assert forked["run"]["status"] == "completed"
            assert echo.executions == 2

            messages = _get_messages(websocket, 5, forked["conversation_id"])
            assert [m["role"] for m in messages] == [
                "user",
                "assistant",
                "tool",
                "user",
                "assistant",
                "tool",
                "assistant",
            ]
            assert messages[4]["tool_calls"][0]["id"] == "ec-9"
            assert json.loads(messages[5]["content"])["output"] == "echo-9"
            assert messages[6]["content"] == "岔路完成"
