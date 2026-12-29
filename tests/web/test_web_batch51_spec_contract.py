"""Batch 5.1：关闭 Phase 5 spec 缺口——审批契约补全（G1/G2/G3 + S2 GC）。

覆盖：
- G2：tool/approval-requested payload 含 spec 必须字段
       （action_type / title / allowed_decisions / tool_call_id）。
- G3：/approve 校验 decision ∈ allowed_decisions；非法 decision → 422；
       decision 不在允许集 → 422。
- G1：/approve resolve 后 JSONL 含 permission/resolved durable 事件
       （审计 trail），可据 approval_id 配对 requested ↔ resolved。
- S2：interactive session 的 approval_queue 在 run 终结后被 GC。
- 兼容：仅传 approved 不传 decision 的旧路径仍然通过（推导）。

与 test_web_phase5_approval.py 共享 uvicorn 真服务器模式（run 需在审批点
暂停，必须并发发 /approve）。
"""

from __future__ import annotations

import asyncio
import json

import pytest
from langchain_core.messages import AIMessage, AIMessageChunk

from agent_harness.session import JsonlSessionStore
from tests.web import _harness as harness


class _BashThenTextImpl:
    """第一次出 bash tool_call（非只读 → 命中 ASK 规则，需审批）；第二次出纯文本收尾。"""

    def bind_tools(self, tools, **kwargs):
        return self

    async def astream(self, messages, **kwargs):
        if not any(getattr(m, "tool_calls", None) for m in messages):
            yield AIMessage(content="", tool_calls=[{
                "name": "bash", "args": {"command": "touch approval_probe"},
                "id": "call1", "type": "tool_call",
            }])
        else:
            yield AIMessageChunk(content="done")


class BashThenTextModel:
    def __call__(self):
        return _BashThenTextImpl()


class _PlanThenTextImpl:
    """第一次出 update_plan tool_call；第二次出纯文本收尾。

    #706：update_plan 在 read-only 档需审批（WORKSPACE_WRITE > READ_ONLY），
    且 `approval_identity` 只认 bash/write → approval_key=None → 事件里的
    allowed_decisions 恒为基础对 `[deny, approve_once]`——「合法但越权」的
    decision（approve_session）才能被 allowed_decisions 成员臂单独拦下
    （bash 请求在 #526/#683/#684 后 allowed 含全部四值，探不出成员臂）。
    """

    def bind_tools(self, tools, **kwargs):
        return self

    async def astream(self, messages, **kwargs):
        if not any(getattr(m, "tool_calls", None) for m in messages):
            yield AIMessage(content="", tool_calls=[{
                "name": "update_plan",
                "args": {"items": [{
                    "id": "1", "content": "跑一步", "activeForm": "跑一步",
                    "status": "pending", "source": "agent",
                }]},
                "id": "call1", "type": "tool_call",
            }])
        else:
            yield AIMessageChunk(content="done")


async def _start_server(tmp_path, monkeypatch, model_cls):
    """薄 wrapper：起服务统一走 `tests/web/_harness.py`（#1534）。

    `model_cls` 是为调用点既有签名保留的：原实现同样忽略它、硬用 `_BashThenTextImpl`。"""
    return await harness.start_test_server(
        tmp_path, monkeypatch,
        model_factory=lambda config, **kw: _BashThenTextImpl(),
    )


async def _shutdown(server, serve_task) -> None:
    """薄 wrapper：拆服务统一走 `tests/web/_harness.py`（#1534）。"""
    await harness.shutdown_test_server(server, serve_task)


def _parse(line: str) -> dict:
    return json.loads(line.removeprefix("data:").strip())


async def _await_run_terminated(store, session_id, deadline=8.0):
    """轮询 JSONL 直到看到 run/completed 或 run/failed。"""
    async with asyncio.timeout(deadline):
        while True:
            evs = store.read_events(session_id)
            if evs and evs[-1].type in ("run/completed", "run/failed"):
                return evs
            await asyncio.sleep(0.05)


@pytest.mark.asyncio
async def test_approval_requested_payload_has_spec_fields(tmp_path, monkeypatch):
    """G2：tool/approval-requested payload 必须含 spec §9 PermissionRequestedData
    的必须字段：action_type / title / allowed_decisions / tool_call_id。
    """
    import httpx2

    server, serve_task, port, _app = await _start_server(
        tmp_path, monkeypatch, BashThenTextModel)
    try:
        client = httpx2.AsyncClient(timeout=None)
        session_id = None
        requested_frame = None
        async with harness.bounded_stream(
            client,
            "POST", f"http://127.0.0.1:{port}/api/sessions",
            "POST /api/sessions 首个 tool/approval-requested",
            json={"task": "跑 bash", "permission_mode": "workspace-write"},
        ) as response:
            assert response.status_code == 200
            async for line in harness.iter_sse_lines(
                response, "POST /api/sessions 首个 tool/approval-requested",
            ):
                if not line.startswith("data:"):
                    continue
                frame = _parse(line)
                if session_id is None:
                    session_id = frame.get("session_id")
                if frame.get("type") == "tool/approval-requested":
                    requested_frame = frame["data"]
                    break
        await client.aclose()

        assert requested_frame is not None, "必须收到 tool/approval-requested"
        # spec 必须字段（03 §9 PermissionRequestedData）
        assert "action_type" in requested_frame, "payload 缺 action_type"
        assert "title" in requested_frame, "payload 缺 title"
        assert "allowed_decisions" in requested_frame, "payload 缺 allowed_decisions"
        assert "tool_call_id" in requested_frame, "payload 缺 tool_call_id"
        # allowed_decisions 必须是列表且含 deny + approve_once（当前支持的子集）
        allowed = requested_frame["allowed_decisions"]
        assert isinstance(allowed, list) and "deny" in allowed and "approve_once" in allowed
        # 批准后清场（让 run 干净结束，避免 serve_task 悬挂）
        store = JsonlSessionStore(root=tmp_path / "sessions")
        async with httpx2.AsyncClient(timeout=5) as ac:
            await ac.post(
                f"http://127.0.0.1:{port}/api/sessions/{session_id}/approve",
                json={"approval_id": requested_frame["approval_id"], "approved": True},
            )
        await _await_run_terminated(store, session_id)
    finally:
        await _shutdown(server, serve_task)


@pytest.mark.asyncio
async def test_approve_with_decision_field(tmp_path, monkeypatch):
    """G3：/approve 接受 decision=approve_once 并 resolve；返回体含 decision。"""
    import httpx2

    server, serve_task, port, _app = await _start_server(
        tmp_path, monkeypatch, BashThenTextModel)
    try:
        client = httpx2.AsyncClient(timeout=None)
        session_id = None
        approval_id = None
        async with harness.bounded_stream(
            client,
            "POST", f"http://127.0.0.1:{port}/api/sessions",
            "POST /api/sessions 首个 tool/approval-requested",
            json={"task": "跑 bash", "permission_mode": "workspace-write"},
        ) as response:
            async for line in harness.iter_sse_lines(
                response, "POST /api/sessions 首个 tool/approval-requested",
            ):
                if not line.startswith("data:"):
                    continue
                frame = _parse(line)
                if session_id is None:
                    session_id = frame.get("session_id")
                if frame.get("type") == "tool/approval-requested":
                    approval_id = frame["data"]["approval_id"]
                    break
        await client.aclose()
        assert approval_id

        store = JsonlSessionStore(root=tmp_path / "sessions")
        async with httpx2.AsyncClient(timeout=5) as ac:
            resp = await ac.post(
                f"http://127.0.0.1:{port}/api/sessions/{session_id}/approve",
                json={"approval_id": approval_id, "decision": "approve_once"},
            )
            assert resp.status_code == 200
            body = resp.json()
            assert body["status"] == "resolved"
            assert body["decision"] == "approve_once"

        await _await_run_terminated(store, session_id)
    finally:
        await _shutdown(server, serve_task)


@pytest.mark.asyncio
async def test_approve_session_decision_resolved_for_cacheable_request(tmp_path, monkeypatch):
    """G3（#526/#684 语义更新）：可缓存身份的审批 allowed_decisions 含全部四档，
    `approve_session` 是合法决策 → 200。batch-51 原钉 422 的前提（allowed =
    [deny, approve_once]）在 #526 给 bash 派生 approval_key 后消失；「合法枚举
    但不在 allowed → 422」的失败关闭钉下沉到服务级
    tests/session/test_service.py::TestResolveApproval。
    """
    import httpx2

    server, serve_task, port, _app = await _start_server(
        tmp_path, monkeypatch, BashThenTextModel)
    try:
        client = httpx2.AsyncClient(timeout=None)
        session_id = None
        approval_id = None
        async with harness.bounded_stream(
            client,
            "POST", f"http://127.0.0.1:{port}/api/sessions",
            "POST /api/sessions 首个 tool/approval-requested",
            json={"task": "跑 bash", "permission_mode": "workspace-write"},
        ) as response:
            async for line in harness.iter_sse_lines(
                response, "POST /api/sessions 首个 tool/approval-requested",
            ):
                if not line.startswith("data:"):
                    continue
                frame = _parse(line)
                if session_id is None:
                    session_id = frame.get("session_id")
                if frame.get("type") == "tool/approval-requested":
                    approval_id = frame["data"]["approval_id"]
                    break
        await client.aclose()
        assert approval_id

        store = JsonlSessionStore(root=tmp_path / "sessions")
        async with httpx2.AsyncClient(timeout=5) as ac:
            resp = await ac.post(
                f"http://127.0.0.1:{port}/api/sessions/{session_id}/approve",
                json={"approval_id": approval_id, "decision": "approve_session"},
            )
            assert resp.status_code == 200
            body = resp.json()
            assert body["status"] == "resolved"
            assert body["decision"] == "approve_session"

        await _await_run_terminated(store, session_id)
    finally:
        await _shutdown(server, serve_task)


@pytest.mark.asyncio
async def test_approve_rejects_disallowed_decision(tmp_path, monkeypatch):
    """G3：decision 合法但不在 requested 事件的 allowed_decisions 内 → 422。

    #706：bash 请求在 #526/#683/#684 后 allowed 含全部四个合法枚举值，原取值
    `approve_session` 已合法（200）。改用 update_plan（read-only 档）请求审批：
    其身份不可缓存 → allowed=`[deny, approve_once]`，`approve_session` 作为
    「合法但越权」取值被 allowed_decisions 成员臂单独拦下；词表臂（非法字符串）
    由 `test_approve_invalid_decision_string_422` 专属覆盖，两臂各有所护。
    """
    import httpx2

    server, serve_task, port, _app = await _start_server(
        tmp_path, monkeypatch, BashThenTextModel)
    # 本用例专用替身：模型在会话构造时（build_runtime）才创建，这里在 POST
    # 前覆写 _start_server 的全局 bash 替身即可生效。
    monkeypatch.setattr(
        "agent_harness.assembly.create_chat_model",
        lambda config, **kw: _PlanThenTextImpl())
    try:
        client = httpx2.AsyncClient(timeout=None)
        session_id = None
        approval_id = None
        async with harness.bounded_stream(
            client,
            "POST", f"http://127.0.0.1:{port}/api/sessions",
            "POST /api/sessions 首个 tool/approval-requested",
            json={"task": "记个计划", "permission_mode": "read-only"},
        ) as response:
            async for line in harness.iter_sse_lines(
                response, "POST /api/sessions 首个 tool/approval-requested",
            ):
                if not line.startswith("data:"):
                    continue
                frame = _parse(line)
                if session_id is None:
                    session_id = frame.get("session_id")
                if frame.get("type") == "tool/approval-requested":
                    approval_id = frame["data"]["approval_id"]
                    # 自证 fixture：allowed 必须恰好是基础对，「合法但越权」
                    # 的探针取值才成立；allowed 集再演进时这里响亮失败。
                    assert frame["data"]["allowed_decisions"] == [
                        "deny", "approve_once"]
                    break
        await client.aclose()
        assert approval_id

        async with httpx2.AsyncClient(timeout=5) as ac:
            resp = await ac.post(
                f"http://127.0.0.1:{port}/api/sessions/{session_id}/approve",
                json={"approval_id": approval_id, "decision": "approve_session"},
            )
            assert resp.status_code == 422

        # 清场：合法批准让 run 收尾
        store = JsonlSessionStore(root=tmp_path / "sessions")
        async with httpx2.AsyncClient(timeout=5) as ac:
            await ac.post(
                f"http://127.0.0.1:{port}/api/sessions/{session_id}/approve",
                json={"approval_id": approval_id, "approved": True},
            )
        await _await_run_terminated(store, session_id)
    finally:
        await _shutdown(server, serve_task)


@pytest.mark.asyncio
async def test_approve_invalid_decision_string_422(tmp_path, monkeypatch):
    """G3：decision 不是合法 PermissionDecision 字符串 → 422。"""
    import httpx2

    server, serve_task, port, _app = await _start_server(
        tmp_path, monkeypatch, BashThenTextModel)
    try:
        client = httpx2.AsyncClient(timeout=None)
        session_id = None
        approval_id = None
        async with harness.bounded_stream(
            client,
            "POST", f"http://127.0.0.1:{port}/api/sessions",
            "POST /api/sessions 首个 tool/approval-requested",
            json={"task": "跑 bash", "permission_mode": "workspace-write"},
        ) as response:
            async for line in harness.iter_sse_lines(
                response, "POST /api/sessions 首个 tool/approval-requested",
            ):
                if not line.startswith("data:"):
                    continue
                frame = _parse(line)
                if session_id is None:
                    session_id = frame.get("session_id")
                if frame.get("type") == "tool/approval-requested":
                    approval_id = frame["data"]["approval_id"]
                    break
        await client.aclose()
        assert approval_id

        async with httpx2.AsyncClient(timeout=5) as ac:
            resp = await ac.post(
                f"http://127.0.0.1:{port}/api/sessions/{session_id}/approve",
                json={"approval_id": approval_id, "decision": "bogus"},
            )
            assert resp.status_code == 422

        store = JsonlSessionStore(root=tmp_path / "sessions")
        async with httpx2.AsyncClient(timeout=5) as ac:
            await ac.post(
                f"http://127.0.0.1:{port}/api/sessions/{session_id}/approve",
                json={"approval_id": approval_id, "approved": True},
            )
        await _await_run_terminated(store, session_id)
    finally:
        await _shutdown(server, serve_task)


@pytest.mark.asyncio
async def test_permission_resolved_event_in_jsonl(tmp_path, monkeypatch):
    """G1：/approve resolve 后 JSONL 含 permission/resolved durable 事件；
    可据 approval_id 把 requested ↔ resolved 配对（审计 trail）。
    """
    import httpx2

    server, serve_task, port, _app = await _start_server(
        tmp_path, monkeypatch, BashThenTextModel)
    try:
        client = httpx2.AsyncClient(timeout=None)
        session_id = None
        approval_id = None
        async with harness.bounded_stream(
            client,
            "POST", f"http://127.0.0.1:{port}/api/sessions",
            "POST /api/sessions 首个 tool/approval-requested",
            json={"task": "跑 bash", "permission_mode": "workspace-write"},
        ) as response:
            async for line in harness.iter_sse_lines(
                response, "POST /api/sessions 首个 tool/approval-requested",
            ):
                if not line.startswith("data:"):
                    continue
                frame = _parse(line)
                if session_id is None:
                    session_id = frame.get("session_id")
                if frame.get("type") == "tool/approval-requested":
                    approval_id = frame["data"]["approval_id"]
                    break
        await client.aclose()
        assert session_id and approval_id

        store = JsonlSessionStore(root=tmp_path / "sessions")
        async with httpx2.AsyncClient(timeout=5) as ac:
            await ac.post(
                f"http://127.0.0.1:{port}/api/sessions/{session_id}/approve",
                json={"approval_id": approval_id, "decision": "deny",
                      "reason": "test deny"},
            )
        evs = await _await_run_terminated(store, session_id)

        # 审计 trail：找到 requested 与 resolved，approval_id 一致
        requested = [e for e in evs if e.type == "tool/approval-requested"]
        resolved = [e for e in evs if e.type == "permission/resolved"]
        assert len(requested) >= 1, "JSONL 必须含 tool/approval-requested"
        assert len(resolved) >= 1, "JSONL 必须含 permission/resolved（审计 trail）"
        assert resolved[0].data["approval_id"] == approval_id
        assert resolved[0].data["decision"] == "deny"
        assert resolved[0].data["reason"] == "test deny"
        # run 被拒后应失败（bash 被拒 → 无 tool_call 配对 → run 收尾）
        assert evs[-1].type == "run/completed"
    finally:
        await _shutdown(server, serve_task)


@pytest.mark.asyncio
async def test_approval_queue_gc_after_run_completes(tmp_path, monkeypatch):
    """S2：interactive session 的 approval_queue 在 run 终结后被 GC。
    run/completed 之后 AppState.approval_queues 不应再持有该 session 的 queue。
    """
    import httpx2

    server, serve_task, port, app = await _start_server(
        tmp_path, monkeypatch, BashThenTextModel)
    try:
        client = httpx2.AsyncClient(timeout=None)
        session_id = None
        approval_id = None
        async with harness.bounded_stream(
            client,
            "POST", f"http://127.0.0.1:{port}/api/sessions",
            "POST /api/sessions 首个 tool/approval-requested",
            json={"task": "跑 bash", "permission_mode": "workspace-write"},
        ) as response:
            async for line in harness.iter_sse_lines(
                response, "POST /api/sessions 首个 tool/approval-requested",
            ):
                if not line.startswith("data:"):
                    continue
                frame = _parse(line)
                if session_id is None:
                    session_id = frame.get("session_id")
                if frame.get("type") == "tool/approval-requested":
                    approval_id = frame["data"]["approval_id"]
                    break
        await client.aclose()
        assert session_id and approval_id

        # run 暂停时 queue 必然存在
        state = app.state.agent
        assert session_id in state.approval_queues, "run 暂停时 queue 必须存在"

        store = JsonlSessionStore(root=tmp_path / "sessions")
        async with httpx2.AsyncClient(timeout=5) as ac:
            await ac.post(
                f"http://127.0.0.1:{port}/api/sessions/{session_id}/approve",
                json={"approval_id": approval_id, "approved": True},
            )
        await _await_run_terminated(store, session_id)

        # done_callback 在 task 终结后被事件循环调度，可能在 JSONL 落盘之后
        # 才执行——固定 0.1s 宽限在全量负载下会早读（在册 flake），改为轮询
        # 等 GC 完成；超时后仍由下方断言报契约失败。
        deadline = asyncio.get_running_loop().time() + 10.0
        while (
            session_id in state.approval_queues
            and asyncio.get_running_loop().time() < deadline
        ):
            await asyncio.sleep(0.05)

        # run 终结后 queue 应被 GC（不泄漏）
        assert session_id not in state.approval_queues, \
            "run 终结后 approval_queue 必须被 GC（防泄漏）"
    finally:
        await _shutdown(server, serve_task)
