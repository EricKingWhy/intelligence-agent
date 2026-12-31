"""续聊端点 + WebSocket 测试（T2 / #132）。

测试 POST /api/sessions/{id}/messages 续聊端点和 WebSocket /api/ws 基础设施。
"""

from __future__ import annotations

import json

import pytest
from fastapi.testclient import TestClient

from agent_harness.config import Settings
from agent_harness.web.app import create_app
from tests.web import _harness as harness


@pytest.fixture
def app_and_client(tmp_path):
    """创建隔离的 FastAPI app + TestClient。"""
    settings = Settings(
        workspace_dir=str(tmp_path),
        model_api_key="test-key",
        model_name="test-model",
        model_provider="openai",
        enable_cors=True,
    )
    app = create_app(settings, allow_testserver=True)
    client = TestClient(app)
    yield app, client


class TestSendMessageEndpoint:
    """POST /api/sessions/{id}/messages 续聊端点。"""

    def test_rule_signal_from_successful_message_request_is_on_user_event(
        self, tmp_path, monkeypatch,
    ):
        """真实 API → SessionService 路径把明确规则信号持久到 genuine user/message。"""
        from langchain_core.messages import AIMessage

        from agent_harness.session.event import USER_MESSAGE
        from tests.scripted_model import ScriptedModel

        monkeypatch.setattr(
            "agent_harness.assembly.create_chat_model",
            lambda config, **kwargs: ScriptedModel([AIMessage(content="done")]),
        )
        app = create_app(Settings(
            _env_file=None,
            workspace_dir=str(tmp_path),
            model_api_key="test-key",
            model_name="deepseek-chat",
            model_provider="deepseek",
            capabilities="{}",
            enable_cors=False,
        ),
        allow_testserver=True,
        )

        with TestClient(app) as client:
            created = client.post("/api/sessions?launch=false", json={})
            assert created.status_code == 200, created.text
            session_id = created.json()["session_id"]

            response = client.post(
                f"/api/sessions/{session_id}/messages",
                json={
                    "content": "后续始终使用 pnpm",
                    "mode": "queue",
                    "remember_as_procedural_rule": True,
                    "budget": {"local": {"max_agent_turns": 1}},
                },
            )
            assert response.status_code == 200, response.text

        user_event = next(
            event for event in app.state.agent.store.read_events(session_id)
            if event.type == USER_MESSAGE
            and event.data.get("content") == "后续始终使用 pnpm"
        )
        assert user_event.data["remember_as_procedural_rule"] is True

    def test_rule_signal_from_successful_new_task_resume_is_on_user_event(
        self, tmp_path, monkeypatch,
    ):
        """新任务 resume API 把显式规则信号写到真实 user/message。"""
        from langchain_core.messages import AIMessage

        from agent_harness.session.event import USER_MESSAGE
        from tests.scripted_model import ScriptedModel

        monkeypatch.setattr(
            "agent_harness.assembly.create_chat_model",
            lambda config, **kwargs: ScriptedModel([AIMessage(content="done")]),
        )
        app = create_app(Settings(
            _env_file=None,
            workspace_dir=str(tmp_path),
            model_api_key="test-key",
            model_name="deepseek-chat",
            model_provider="deepseek",
            capabilities="{}",
            enable_cors=False,
        ),
        allow_testserver=True,
        )

        with TestClient(app) as client:
            created = client.post("/api/sessions?launch=false", json={})
            assert created.status_code == 200, created.text
            session_id = created.json()["session_id"]

            response = client.post(
                f"/api/sessions/{session_id}/resume",
                json={
                    "task": "后续始终使用 pnpm",
                    "remember_as_procedural_rule": True,
                    "budget": {"local": {"max_agent_turns": 1}},
                },
            )
            assert response.status_code == 200, response.text

        user_event = next(
            event for event in app.state.agent.store.read_events(session_id)
            if event.type == USER_MESSAGE
            and event.data.get("content") == "后续始终使用 pnpm"
        )
        assert user_event.data["remember_as_procedural_rule"] is True

    def test_messages_endpoint_not_found(self, app_and_client):
        """不存在的 session → 404。"""
        _, client = app_and_client
        response = client.post(
            "/api/sessions/nonexistent-uuid/messages",
            json={
                "content": "hello",
                "mode": "queue",
                "remember_as_procedural_rule": True,
            },
        )
        assert response.status_code == 404

    def test_rule_signal_is_a_supported_message_field(self, app_and_client):
        _, client = app_and_client
        response = client.post(
            "/api/sessions/nonexistent-uuid/messages",
            json={
                "content": "后续始终使用 pnpm",
                "remember_as_procedural_rule": True,
            },
        )
        assert response.status_code == 404

    def test_rule_signal_requires_a_real_task_on_create_and_resume(self, app_and_client):
        _, client = app_and_client
        create = client.post(
            "/api/sessions?launch=false",
            json={"remember_as_procedural_rule": True},
        )
        resume = client.post(
            "/api/sessions/nonexistent-uuid/resume",
            json={"remember_as_procedural_rule": True},
        )
        assert create.status_code == 422
        assert resume.status_code == 422

    def test_rule_signal_is_rejected_for_same_run_resume(self, app_and_client):
        _, client = app_and_client
        response = client.post(
            "/api/sessions/nonexistent-uuid/resume",
            json={
                "task": "继续当前运行",
                "run_id": "run-1",
                "resume_basis": "user",
                "remember_as_procedural_rule": True,
            },
        )
        assert response.status_code == 422

    def test_rule_signal_rejects_blank_user_input(self, app_and_client):
        _, client = app_and_client
        create = client.post(
            "/api/sessions",
            json={"task": "   ", "remember_as_procedural_rule": True},
        )
        resume = client.post(
            "/api/sessions/nonexistent-uuid/resume",
            json={"task": "   ", "remember_as_procedural_rule": True},
        )
        message = client.post(
            "/api/sessions/nonexistent-uuid/messages",
            json={"content": "   ", "remember_as_procedural_rule": True},
        )
        assert create.status_code == 422
        assert resume.status_code == 422
        assert message.status_code == 422

    def test_messages_endpoint_invalid_mode(self, app_and_client):
        """mode 不合法 → 422。"""
        _, client = app_and_client
        response = client.post(
            "/api/sessions/some-id/messages",
            json={"content": "hello", "mode": "invalid"},
        )
        assert response.status_code == 422

    def test_messages_endpoint_empty_content(self, app_and_client):
        """content 为空 → 422。"""
        _, client = app_and_client
        response = client.post(
            "/api/sessions/some-id/messages",
            json={"content": "", "mode": "queue"},
        )
        assert response.status_code == 422

    def test_messages_endpoint_unsafe_session_id(self, app_and_client):
        """session_id 含反斜杠 → 422（路径逃逸防护）。

        正斜杠在 URL 路径里会被 FastAPI 拆段，测不到校验；
        反斜杠作为单个段传入 → service 层 InvalidSessionId → 422。
        """
        _, client = app_and_client
        response = client.post(
            "/api/sessions/a\\b/messages",
            json={"content": "hello", "mode": "queue"},
        )
        assert response.status_code == 422


class TestQueueCancelEndpoint:
    """POST /api/sessions/{id}/queue/{queue_id}/cancel。"""

    def test_cancel_queue_not_found(self, app_and_client):
        """不存在的 session → 404。"""
        _, client = app_and_client
        response = client.post(
            "/api/sessions/nonexistent/queue/fake-queue-id/cancel",
        )
        assert response.status_code == 404


class TestWebSocketBasics:
    """WebSocket /api/ws 基础设施。"""

    def test_ws_connect_and_ping_pong(self, app_and_client):
        """WS 建连 + ping/pong 心跳。"""
        _, client = app_and_client
        with client.websocket_connect("/api/ws") as ws:
            ws.send_text(json.dumps({"type": "ping"}))
            msg = harness.bounded_ws_receive(ws, wait_point="WS 建连后 ping 的 pong 帧")
            payload = json.loads(msg)
            assert payload["type"] == "pong"

    def test_ws_subscribe_nonexistent_session(self, app_and_client):
        """subscribe 不存在的 session → error。"""
        _, client = app_and_client
        with client.websocket_connect("/api/ws") as ws:
            ws.send_text(json.dumps({"type": "subscribe", "session_id": "nonexistent"}))
            msg = harness.bounded_ws_receive(ws, wait_point="WS subscribe 不存在会话的 error 帧")
            payload = json.loads(msg)
            assert payload["type"] == "error"

    def test_ws_invalid_json(self, app_and_client):
        """非 JSON 消息 → error。"""
        _, client = app_and_client
        with client.websocket_connect("/api/ws") as ws:
            ws.send_text("not json at all")
            msg = harness.bounded_ws_receive(ws, wait_point="WS 非法 JSON 的 error 帧")
            payload = json.loads(msg)
            assert payload["type"] == "error"
            assert "invalid JSON" in payload["message"]

    def test_ws_unknown_message_type_ignored(self, app_and_client):
        """未知 type → 无响应（不报错，连接保持）。"""
        _, client = app_and_client
        with client.websocket_connect("/api/ws") as ws:
            ws.send_text(json.dumps({"type": "unknown_command"}))
            ws.send_text(json.dumps({"type": "ping"}))
            msg = harness.bounded_ws_receive(ws, wait_point="WS 未知消息类型后 ping 的 pong 帧")
            payload = json.loads(msg)
            assert payload["type"] == "pong"


class TestWebSocketMultisession:
    """多会话订阅：单 WS 连接订阅多个 session。"""

    def test_ws_subscribe_multiple_sessions(self, app_and_client):
        """subscribe 两个不存在 session → 两个 error 帧。"""
        _, client = app_and_client
        with client.websocket_connect("/api/ws") as ws:
            ws.send_text(json.dumps({"type": "subscribe", "session_id": "sess-a"}))
            msg1 = harness.bounded_ws_receive(ws, wait_point="WS 多会话订阅第一个 error 帧")
            payload1 = json.loads(msg1)
            assert payload1["type"] == "error"

            ws.send_text(json.dumps({"type": "subscribe", "session_id": "sess-b"}))
            msg2 = harness.bounded_ws_receive(ws, wait_point="WS 多会话订阅第二个 error 帧")
            payload2 = json.loads(msg2)
            assert payload2["type"] == "error"

    def test_ws_subscribe_then_ping(self, app_and_client):
        """subscribe 后仍可 ping → 连接保持。"""
        _, client = app_and_client
        with client.websocket_connect("/api/ws") as ws:
            ws.send_text(json.dumps({"type": "subscribe", "session_id": "nope"}))
            harness.bounded_ws_receive(ws, wait_point="WS subscribe 后 error 帧")  # error frame

            ws.send_text(json.dumps({"type": "ping"}))
            msg = harness.bounded_ws_receive(ws, wait_point="WS subscribe 后 ping 的 pong 帧")
            payload = json.loads(msg)
            assert payload["type"] == "pong"


class TestWebSocketDisconnectCleanup:
    """断开连接后服务端仍可服务新连接（不崩溃）。

    真正的「订阅者归零」断言在 tests/web/test_web_ws_relay.py::
    test_ws_disconnect_cleans_subscriber（需要真实在途 run + RunManager 内部状态）；
    这里只做轻量的连接级 smoke：断开后服务端可继续接受新连接。
    """

    def test_ws_disconnect_does_not_crash(self, app_and_client):
        """WS 断开后服务端不崩溃，可继续接受新连接。"""
        _, client = app_and_client
        with client.websocket_connect("/api/ws") as ws:
            ws.send_text(json.dumps({"type": "ping"}))
            harness.bounded_ws_receive(ws, wait_point="WS 断连前 ping 的帧")
        # 断开后再次建连验证服务端仍然正常
        with client.websocket_connect("/api/ws") as ws2:
            ws2.send_text(json.dumps({"type": "ping"}))
            msg = harness.bounded_ws_receive(ws2, wait_point="WS 重连后 ping 的 pong 帧")
            payload = json.loads(msg)
            assert payload["type"] == "pong"


class TestCrashReconcileGuard:
    """T8 #138：崩溃遗留（UNKNOWN tool_call）续聊的恢复闸门（`#1327` 起自动裁决）。

    不变量 #13/#14：Ledger reconcile 是唯一恢复入口；UNKNOWN 高风险副作用
    绝不能替模型猜结论。`#1327` 起"猜"被"按操作类型自动裁决"取代：`bash` 是
    MUTATING ⇒ 自动 ABANDON ⇒ 账本落 `CANCELLED`，合成的 tool/result 如实写
    "崩溃时结果未知"（不伪造成功/失败），绝不盲重跑那条调用。
    """

    def _seed_crashed_unknown(self, app, session_id: str) -> None:
        import asyncio

        from agent_harness.session import Session
        from agent_harness.session.event import TOOL_CALL, USER_MESSAGE
        from agent_harness.storage import Operation, OperationState

        state = app.state.agent
        # `#1327` 起续聊会走到 launch（不再 409）：会话需要 workspace 映射，
        # 与 `test_terminal_operation_is_reconciled_then_continue_succeeds` 同款。
        session = Session.start(
            state.store, session_id=session_id,
            workspace_registry=state.workspace_registry,
        )
        run_id, _ = session.begin_run()
        session.append(USER_MESSAGE, {"content": "删库"}, run_id=run_id)
        session.append(
            TOOL_CALL,
            {
                "tool_call_id": "call-1",
                "tool_name": "bash",
                "args": {"command": "rm -rf /prod"},
            },
            run_id=run_id,
        )

        async def _seed() -> None:
            await state.ensure_stores()
            await state.operation_ledger.create(Operation(
                tool_call_id="call-1",
                session_id=session_id,
                run_id=run_id,
                agent_id="default",
                tool_name="bash",
                args_identity='{"command": "rm -rf /prod"}',
                state=OperationState.PENDING,
                started_at="2026-09-09T00:00:00+00:00",
            ))
            await state.operation_ledger.update_state(
                session_id, "call-1", OperationState.RUNNING
            )
            await state.operation_ledger.update_state(
                session_id, "call-1", OperationState.UNKNOWN
            )

        asyncio.run(_seed())

    def test_unknown_operation_auto_adjudicated_then_continue_succeeds(
        self, tmp_path, monkeypatch
    ):
        """`#1327` 起：崩溃遗留的 UNKNOWN tool_call 续聊不再 409，而是自动裁决后继续。

        `bash`（MUTATING）+ 副作用未知 ⇒ 恢复入口按操作类型自动 ABANDON ⇒
        账本落 `CANCELLED`，续聊正常继续（200）。fail-closed 精神保留在新断言里：
        1. 那条 `rm -rf /prod` 没有被盲重跑（账本 CANCELLED + verdict ABANDON，
           不是 RETRY/SUCCEEDED；事件流里只有种子那一条 tool/call）。
        2. 没有伪造结论：合成的 tool/result 是失败（`ok` 为假）且如实写
           "崩溃时结果未知"，不是一条伪造的成功/失败断言。
        """
        import asyncio
        import json

        from fastapi.testclient import TestClient
        from langchain_core.messages import AIMessage

        from agent_harness.config import Settings
        from agent_harness.session.event import (
            OPERATION_RECONCILED,
            TOOL_CALL,
            TOOL_RESULT,
        )
        from agent_harness.storage import OperationState
        from agent_harness.web.app import create_app
        from tests.scripted_model import ScriptedModel

        # 恢复后新 run 的模型：只说 done，不发起任何工具调用。
        # （自建 app：`openai` provider 本树不认，用隔壁用例同款 deepseek 配置；
        # `create_chat_model` 仍被替身接管，不发生真实请求。）
        monkeypatch.setattr(
            "agent_harness.assembly.create_chat_model",
            lambda config, **kw: ScriptedModel([AIMessage(content="done")]),
        )
        app = create_app(Settings(
            _env_file=None, workspace_dir=str(tmp_path),
            model_api_key="sk-test", model_provider="deepseek",
            model_name="deepseek-chat", enable_cors=False,
        ),
        allow_testserver=True,
        )
        client = TestClient(app)
        session_id = "crashed-unknown"
        self._seed_crashed_unknown(app, session_id)

        response = client.post(
            f"/api/sessions/{session_id}/messages",
            json={"content": "继续", "mode": "queue"},
        )

        # （1）自动裁决后续聊正常继续：200，不是 409。
        assert response.status_code == 200, response.text

        # （2）bash（MUTATING）+ 副作用未知 ⇒ 自动 ABANDON ⇒ 账本 CANCELLED。
        async def _row_state():
            op = await app.state.agent.operation_ledger.get(session_id, "call-1")
            return op.state

        assert asyncio.run(_row_state()) is OperationState.CANCELLED
        reconciled = {
            e.data["tool_call_id"]: e.data["verdict"]
            for e in app.state.agent.store.read_events(session_id)
            if e.type == OPERATION_RECONCILED
        }
        assert reconciled == {"call-1": "ABANDON"}

        # （3）没有盲重跑：事件流里只有种子那一条 tool/call（call-1 没被重新执行）。
        events = app.state.agent.store.read_events(session_id)
        seed_calls = [
            e for e in events
            if e.type == TOOL_CALL and e.data.get("tool_call_id") == "call-1"
        ]
        assert len(seed_calls) == 1, "自动裁决不得重新执行那条高风险调用"

        # （4）不伪造结论：合成的 tool/result 是失败且如实写"未知"。
        results = [
            e for e in events
            if e.type == TOOL_RESULT and e.data.get("tool_call_id") == "call-1"
        ]
        assert results, "ABANDON 必须合成一条可忽略的被动通知（tool/result）"
        payload = json.loads(results[0].data["content"])
        assert payload["ok"] is False, "合成结果不得伪装成成功"
        assert "已按规则自动裁决放弃" in payload["message"]

    def test_terminal_operation_is_reconciled_then_continue_succeeds(
        self, tmp_path, monkeypatch
    ):
        """Ledger 有终态 → 精确回填后照常续跑（守卫不误伤正常路径）。"""
        import asyncio

        from fastapi.testclient import TestClient
        from langchain_core.messages import AIMessage

        from agent_harness.config import Settings
        from agent_harness.session import Session
        from agent_harness.session.event import TOOL_CALL, USER_MESSAGE
        from agent_harness.storage import Operation, OperationState
        from agent_harness.web.app import create_app
        from tests.scripted_model import ScriptedModel

        monkeypatch.setattr(
            "agent_harness.assembly.create_chat_model",
            lambda config, **kw: ScriptedModel([AIMessage(content="done")]),
        )
        app = create_app(Settings(
            _env_file=None, workspace_dir=str(tmp_path),
            model_api_key="sk-test", model_provider="deepseek",
            model_name="deepseek-chat", enable_cors=False,
        ),
        allow_testserver=True,
        )
        client = TestClient(app)
        state = app.state.agent
        session_id = "crashed-succeeded"
        session = Session.start(
            state.store,
            session_id=session_id,
            workspace_registry=state.workspace_registry,
        )
        run_id, _ = session.begin_run()
        session.append(USER_MESSAGE, {"content": "跑测试"}, run_id=run_id)
        session.append(
            TOOL_CALL,
            {"tool_call_id": "call-1", "tool_name": "bash", "args": {"command": "pytest"}},
            run_id=run_id,
        )

        async def _seed() -> None:
            await state.ensure_stores()
            await state.operation_ledger.create(Operation(
                tool_call_id="call-1",
                session_id=session_id,
                run_id=run_id,
                agent_id="default",
                tool_name="bash",
                args_identity='{"command": "pytest"}',
                state=OperationState.PENDING,
                started_at="2026-09-09T00:00:00+00:00",
            ))
            await state.operation_ledger.update_state(
                session_id, "call-1", OperationState.RUNNING
            )
            await state.operation_ledger.update_state(
                session_id, "call-1", OperationState.SUCCEEDED
            )

        asyncio.run(_seed())

        response = client.post(
            f"/api/sessions/{session_id}/messages",
            json={"content": "继续", "mode": "queue"},
        )

        assert response.status_code == 200
        events = app.state.agent.store.read_events(session_id)
        assert any(
            e.type == "tool/result" and e.data["tool_call_id"] == "call-1"
            for e in events
        )


class TestTypedEvents:
    """新 typed SessionEvent 词汇表注册。"""

    def test_new_event_types_in_vocabulary(self):
        """4 个新事件类型都在 EVENT_TYPES 里（durable 词汇表）。"""
        from agent_harness.session.event import EVENT_TYPES

        assert "message/queued" in EVENT_TYPES
        assert "queue/cancelled" in EVENT_TYPES
        assert "steer/requested" in EVENT_TYPES
        assert "steer/applied" in EVENT_TYPES

    def test_new_event_constants_exist(self):
        """常量导出可用。"""
        from agent_harness.session.event import (
            MESSAGE_QUEUED,
            QUEUE_CANCELLED,
            STEER_APPLIED,
            STEER_REQUESTED,
        )

        assert MESSAGE_QUEUED == "message/queued"
        assert QUEUE_CANCELLED == "queue/cancelled"
        assert STEER_REQUESTED == "steer/requested"
        assert STEER_APPLIED == "steer/applied"
