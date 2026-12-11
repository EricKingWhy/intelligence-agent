"""Provider 预算、失败隔离与 run_id 对账（V2 context provider）。

#1719：V1 的 `MemoryContextProvider` / `MemoryWriteback` / `FakeMemoryCapability`
已随 #1491 退役删除。这里只留**仍然活着**的通用契约——builder 侧裁剪、provider
失败不拖垮 run、降级事件带 run_id。V2 自己的预算/授权/超时/脱敏断言在
`tests/memory/v2/test_v2_recall.py`，不再抄一份。
"""

import asyncio

import pytest
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage

from agent_harness.agent import AgentRuntime
from agent_harness.context.builder import ContextBuilder
from agent_harness.memory.v2.recall import MemoryV2ContextProvider
from agent_harness.session import RUN_STARTED, USER_MESSAGE
from agent_harness.tooling import ToolExecutor, ToolRegistry
from tests.conftest import make_session
from tests.scripted_model import ScriptedModel


class _BrokenRecall:
    """检索永久失败：V2 provider 应降级为空消息 + 一条脱敏的 memory/degraded。"""

    async def list_profiles(self, *args, **kwargs):
        raise RuntimeError("credential-must-not-appear")

    async def hybrid_search(self, *args, **kwargs):
        raise AssertionError("profile failure should short-circuit recall")


@pytest.mark.asyncio
async def test_builder_clips_provider_that_ignores_budget(tmp_path):
    session = make_session(tmp_path)
    session.append(USER_MESSAGE, {"content": "hello"})

    class Oversized:
        async def select(self, session, token_budget):
            return [SystemMessage(content="memory " * 1000)]

    builder = ContextBuilder(ScriptedModel([]), max_context_tokens=500, context_providers=[Oversized()])
    messages = await builder.build(session)
    assert "Protected task facts are source-linked context" in messages[0].content
    assert any(
        isinstance(message, HumanMessage)
        and message.content.startswith("## Protected task facts\n")
        for message in messages
    )
    assert messages[-1:] == session.derive_messages()


@pytest.mark.asyncio
async def test_replacement_context_provider_cannot_fail_runtime(tmp_path):
    class Broken:
        async def select(self, session, token_budget):
            raise ConnectionError("private-provider-error")

    registry = ToolRegistry()
    runtime = AgentRuntime(ScriptedModel([AIMessage(content="done")]), registry, ToolExecutor(registry),
                           context_providers=[Broken()])
    assert (await runtime.run(make_session(tmp_path), "hello")).final_text == "done"


@pytest.mark.asyncio
async def test_memory_recall_failure_degrades_without_leaking_or_failing_run(tmp_path):
    """V2 provider 在 run 内失败：run 照常完成，降级事件脱敏（不回显异常消息）。

    这条是 **runtime 级接线钉**：经 `AgentRuntime.run` 走一遍，证明 provider 失败
    被 runtime 吞掉、降级事件落进真实 session。此处按 runtime 级重复钉同一组事实
    （单元级已在 `tests/memory/v2/test_v2_recall.py`），因为本用例证明的是经
    `AgentRuntime.run` 的接线不会丢掉降级/脱敏。
    """
    session = make_session(tmp_path)
    registry = ToolRegistry()
    runtime = AgentRuntime(
        ScriptedModel([AIMessage(content="done")]), registry, ToolExecutor(registry),
        context_providers=[MemoryV2ContextProvider(_BrokenRecall())],
    )

    assert (await runtime.run(session, "hello")).final_text == "done"

    degraded = [event for event in session.events if event.type == "memory/degraded"]
    assert len(degraded) == 1
    assert "credential" not in str(degraded[0].data)
    assert degraded[0].data["reason_code"] == "retrieval_unavailable"


@pytest.mark.asyncio
async def test_cancellation_propagates_and_writes_no_degraded_event(tmp_path):
    """取消不是降级：provider 只吞 `Exception`，`CancelledError` 必须穿透
    （否则 run 被取消时会多出一条误导的 memory/degraded）。"""
    session = make_session(tmp_path)

    class Blocking:
        async def list_profiles(self, *args, **kwargs):
            await asyncio.Event().wait()

        async def hybrid_search(self, *args, **kwargs):
            raise AssertionError("unreachable")

    provider = MemoryV2ContextProvider(Blocking(), timeout_seconds=60)
    task = asyncio.create_task(provider.select(session, 100))
    await asyncio.sleep(0.01)  # 让 select 进入阻塞的 list_profiles
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not any(event.type == "memory/degraded" for event in session.events)


@pytest.mark.asyncio
async def test_degraded_event_carries_run_id(tmp_path):
    """MEMORY_DEGRADED 必须带 run_id（R3-7 跨层对账）：事件要能定位到
    具体哪一轮 run 的上下文构建发生了降级。run 上下文经 session 层的
    contextvar 传递（runtime 设置、provider 读取），不改变 Provider 协议。"""
    session = make_session(tmp_path)
    registry = ToolRegistry()
    runtime = AgentRuntime(
        ScriptedModel([AIMessage(content="done")]), registry, ToolExecutor(registry),
        context_providers=[MemoryV2ContextProvider(_BrokenRecall())],
    )
    await runtime.run(session, "hello")

    degraded = [event for event in session.events if event.type == "memory/degraded"]
    assert len(degraded) == 1
    run_started = next(event for event in session.events if event.type == RUN_STARTED)
    assert degraded[0].run_id == run_started.run_id
