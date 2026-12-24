"""#298 / MEM-V2-2 T7：runner 的入队、恢复、并发，以及两个具体实现（AC1 / AC6 / AC10 / R1 / R11 / R12）。

存储全部是真的（同一 `memory-v2.db` + 真的 JSONL 会话日志），只有模型是脚本替身。
理由是这几组断言的性质：

- AC6/恢复：判据是"磁盘上的状态说了算"（job 终态 + 记录行），假存储证明不了；
- AC10：判据是**调用是否返回**（形成被卡住时 `notify_run_finished` 仍必须返回），
  这件事只有真的把执行放到后台任务里才成立；
- R11：判据是**同时在飞的任务峰值**，而它由 `Semaphore` 与"认领即派发"两件事共同决定——
  T7 施工中正是靠这组读数发现泵写成串行会让并发上限静默退化成 1。

会话日志也不是替身：`runner` 刻意**只从日志重建事件切片**（新鲜路径与恢复路径同一段代码），
所以"候选能引到 `e1`"这件事本身就证明切片是从日志切出来的——投影的别名只发给它看到的事件。
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import sqlite3
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import pytest_asyncio
from langchain_core.messages import HumanMessage

from agent_harness.context.builder import preview_constraint_registration
from agent_harness.identity import (
    IdentityContext,
    identity_context_var,
    set_identity_context,
)
from agent_harness.memory.v2.budget import MemoryModelRole
from agent_harness.memory.v2.capability import MemoryV2Service
from agent_harness.memory.v2.executor import (
    DegradedReason,
    MemoryJobExecutor,
    MemoryModelCall,
    MemoryModelStage,
)
from agent_harness.memory.v2.jobs import (
    MemoryJobOutcome,
    MemoryJobStage,
    MemoryV2JobStore,
)
from agent_harness.memory.v2.projection import build_formation_input
from agent_harness.memory.v2.roles import MemoryModelRoles
from agent_harness.memory.v2.runner import (
    DEFAULT_MAX_CONCURRENCY,
    ChatModelInvoker,
    MemoryJobRunner,
    SessionEventSink,
    _seconds_until_claimable,
    idempotency_key,
    run_slice_bounds,
)
from agent_harness.memory.v2.store import SqliteMemoryV2Store
from agent_harness.model.config import ModelConfig
from agent_harness.model.fallback import is_transient_model_error
from agent_harness.session import (
    COMPACTION_END,
    COMPACTION_START,
    CONTEXT_COMPACTED,
    MODEL_COMPLETED,
    RUN_COMPLETED,
    RUN_STARTED,
    USER_MESSAGE,
    Session,
)
from agent_harness.session.derive import (
    build_protected_fact_data,
    derive_messages_with_source_ranges,
    derive_protected_facts,
)
from agent_harness.session.errors import SessionNotFound
from agent_harness.session.event import (
    MEMORY_DEGRADED,
    MEMORY_HUMAN_BLOCKED,
    MEMORY_HUMAN_UPDATED,
    MEMORY_UPDATED,
    TASK_PROTECTED_FACT,
)
from agent_harness.session.store import JsonlSessionStore

SESSION = "session-1"
RUN = "run-1"


# --------------------------------------------------------------------------------------
# 环境
# --------------------------------------------------------------------------------------


@dataclass
class Env:
    path: object
    store: SqliteMemoryV2Store
    jobs: MemoryV2JobStore
    service: MemoryV2Service
    sessions: JsonlSessionStore
    #: `(session_id, run_id)` → 本轮起点（= runtime 的 `arms.memory_event_start`）。
    #: 由 `_seed_run` 在写 user 消息**之前**记下，`_notify` 据此复现生产口径的
    #: 事件切片。刻意**不**存事件列表本身：那样每次 notify 都会拿到一份过期的快照。
    marks: dict[tuple[str, str], int] = field(default_factory=dict)


@pytest_asyncio.fixture
async def env(tmp_path) -> Env:
    path = tmp_path / "memory-v2.db"
    store = SqliteMemoryV2Store(path)
    await store.initialize()
    jobs = MemoryV2JobStore(path)
    await jobs.initialize()
    return Env(
        path=path, store=store, jobs=jobs,
        service=MemoryV2Service(store),
        sessions=JsonlSessionStore(tmp_path / "sessions"),
    )


def _model_config(provider: str) -> ModelConfig:
    return ModelConfig(
        provider=provider, model_name=f"{provider}-model", api_key="unit-test-key",
        base_url="http://localhost:1", temperature=0.0,
    )


def _roles(*, fallback: bool = False) -> MemoryModelRoles:
    return MemoryModelRoles(
        primary=_model_config("senseaudio"),
        fallback=_model_config("qwen") if fallback else None,
    )


def _open_session(env: Env, session_id: str = SESSION) -> Session:
    """按**盘上现状**打开会话：seq 计数器要对得上，否则第二条 append 会撞号。"""
    return Session(session_id, env.sessions, events=env.sessions.read_events(session_id))


def _seed_run(
    env: Env, *, session_id: str = SESSION, run_id: str = RUN, user_text: str = "请以后都用 pnpm 装依赖",
    assistant_text: str = "好的", opt_out: bool = False, with_reply: bool = True,
) -> None:
    """往会话日志里写一轮，**顺序与 `_drive` 逐条一致**。

    生产顺序是：先写 user 消息，再 `begin_run`（写 `run/started`），最后模型回复。
    关键的一条：写 user 消息时**不传 `run_id`**（`Session.append` 的 `run_id` 默认就是
    `None`），所以本轮 user 事件的 `run_id` 是 `None`。

    早先这里给 user 消息补了 `run_id`，于是 fixture 描述了一个**产出方到不了的世界**：
    "本轮用户发言属于本轮"这件事靠一个生产里不存在的字段成立。后果是 `_slice` 按
    `run_id` 过滤的缺陷被完全遮住（T7b 实测，见 `run_slice_bounds` 的 docstring）。
    改 fixture 而不是改断言——断言本身是对的。
    """
    session = _open_session(env, session_id)
    env.marks[(session_id, run_id)] = session.mark()
    data: dict = {"content": user_text}
    if opt_out:
        data["memory_opt_out"] = True
    session.append(USER_MESSAGE, data)
    session.append(RUN_STARTED, {"turn_index": 1}, run_id=run_id)
    if with_reply:
        session.append(MODEL_COMPLETED, {"content": assistant_text}, run_id=run_id)


# --------------------------------------------------------------------------------------
# 模型替身
# --------------------------------------------------------------------------------------


class FakeInvoker:
    """按 `stage` 分队列、按顺序回放的脚本替身（与 T6 的用例同款：调用顺序可数）。"""

    def __init__(
        self, *, formation: list, adjudication: list,
        constraint_extraction: list | None = None,
    ) -> None:
        self._queues = {
            MemoryModelStage.FORMATION: list(formation),
            MemoryModelStage.ADJUDICATION: list(adjudication),
            MemoryModelStage.PROTECTED_FACT_EXTRACTION: list(constraint_extraction or []),
        }
        self.calls: list[MemoryModelCall] = []

    async def __call__(self, call: MemoryModelCall) -> str:
        self.calls.append(call)
        queue = self._queues[call.stage]
        if not queue:
            raise AssertionError(f"unscripted {call.stage.value} call")
        item = queue.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


def _formation_candidate() -> str:
    """证据引 `e1`：那是**投影**发给本轮用户消息的别名，只能从日志切出的切片里得到。"""
    return json.dumps({
        "decision": "CANDIDATES",
        "candidates": [{
            "kind": "semantic", "tier": "collection",
            "content": "用户偏好用 pnpm 安装依赖",
            "payload": {"kind": "semantic", "subject": "包管理器", "fact": "偏好 pnpm",
                        "category": "preference"},
            "importance": 0.8, "strength": 0.9,
            "evidence": [{"event_id": "e1", "role": "user", "excerpt": "请用 pnpm"}],
            "sensitivity": "ordinary",
        }],
        "skip_reason": None,
    }, ensure_ascii=False)


def _formation_no_memory() -> str:
    return json.dumps(
        {"decision": "NO_MEMORY", "candidates": [], "skip_reason": "no_durable_value"},
        ensure_ascii=False)


def _add_verdict() -> str:
    return json.dumps({"results": [{
        "action": "ADD", "target_memory_id": None, "reason_code": "durable_new",
        "result": {
            "kind": "semantic", "tier": "collection",
            "content": "用户偏好用 pnpm 安装依赖",
            "payload": {"kind": "semantic", "subject": "包管理器", "fact": "偏好 pnpm",
                        "category": "preference"},
            "importance": 0.8, "strength": 0.9,
            "evidence": [{"event_id": "e1", "role": "user", "excerpt": "请用 pnpm"}],
        },
    }]}, ensure_ascii=False)


def _executor(env: Env, invoker) -> MemoryJobExecutor:
    return MemoryJobExecutor(
        jobs=env.jobs, writer=env.service, searcher=env.service, invoker=invoker,
        session_store=env.sessions,
    )


def _unscripted() -> FakeInvoker:
    """**被调用就会响亮失败**的替身——当"这条路不该有模型调用"的用例的默认值。

    比"返回一个空对象"硬：后者会让"多调了一次模型"变成安静的多写一条记忆。
    """
    return FakeInvoker(formation=[], adjudication=[])


def _working(*, calls: int = 1, constraint_extraction: list | None = None) -> FakeInvoker:
    """一条能走完全程的脚本：每个 job 一次 formation + 一次 adjudication。"""
    return FakeInvoker(formation=[_formation_candidate()] * calls,
                       adjudication=[_add_verdict()] * calls,
                       constraint_extraction=constraint_extraction)


def _runner(env: Env, invoker=None, *, executor=None, **kwargs) -> MemoryJobRunner:
    values: dict = {
        "jobs": env.jobs, "sessions": env.sessions,
        "executor": executor if executor is not None else _executor(
            env, invoker if invoker is not None else _unscripted()),
        "roles": _roles(),
    }
    values.update(kwargs)
    return MemoryJobRunner(**values)


async def _notify(runner: MemoryJobRunner, env: Env, **overrides) -> object:
    """按**生产口径**调用一次终结通知（默认是合格的那一种）。

    `events` 取 `session.since(run_mark)`——runtime 交给宿主的就是这个（见
    `AgentRuntime._notify_memory_formation`）。它**不等于**"筛出本 run 的事件"：
    本轮 user 消息的 `run_id` 是 `None`，按 run_id 筛会把它筛掉，于是资格判定
    看不到用户输入、切片里也拿不到它的别名。两者在日志上的差别就是本文件第 5 节
    那两条回归锁要钉的东西。
    """
    session_id = overrides.pop("session_id", SESSION)
    run_id = overrides.pop("run_id", RUN)
    if "events" not in overrides:
        mark = env.marks[(session_id, run_id)]
        overrides["events"] = env.sessions.read_events(session_id)[mark:]
    values: dict = {
        "session_id": session_id, "run_id": run_id,
        "terminal_status": overrides.pop("terminal_status", "completed"),
        **overrides,
    }
    return await runner.notify_run_finished(**values)


# --------------------------------------------------------------------------------------
# 直接查库（终态行不在 `list_recoverable` 里，只能这样数）
# --------------------------------------------------------------------------------------


def _rows(env: Env, table: str) -> list[dict]:
    connection = sqlite3.connect(env.path)
    try:
        connection.row_factory = sqlite3.Row
        return [dict(row) for row in connection.execute(f"SELECT * FROM {table}")]
    finally:
        # 必须显式关：`with sqlite3.connect(...)` 只管事务，不管连接生命周期，
        # 泄漏的读连接会一直握着 WAL 的读锁。
        connection.close()


def _job_rows(env: Env) -> list[dict]:
    # #1494 / ADR-0058 D4：job 状态已从 SQLite 移到 memory-state/jobs/<job_id>.json。
    return [
        json.loads(path.read_text(encoding="utf-8"))
        for path in sorted(env.jobs.root.jobs_dir.glob("*.json"))
    ]


def _memory_rows(env: Env) -> list[dict]:
    return _rows(env, "memory_v2_records")


# --------------------------------------------------------------------------------------
# 1. 入队与资格（AC1 / R1）
# --------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_one_eligible_run_maps_to_one_job(env: Env) -> None:
    """R1：同一个 run 反复终结 ⇒ 同一行（不是同一个键入队两次）。"""
    _seed_run(env)
    runner = _runner(env, _working())
    first = await _notify(runner, env)
    second = await _notify(runner, env)
    await runner.drain()

    assert first is not None and second is not None
    assert first.job_id == second.job_id, "the same run must not create a second job"
    assert len(_job_rows(env)) == 1


@pytest.mark.asyncio
async def test_job_row_carries_the_run_id(env: Env) -> None:
    """`run_id` 必须**落成一列**：恢复只能靠 `(session_id, run_id)` 切事件。

    这条是 T7 与 T5 的接口变更的判据。塞进 `state` 的实现在这里也过——但它会在第一次
    `transition` 时被整体覆写掉，所以下面第二条断言（终态行仍带 run_id）比第一条更硬。
    """
    _seed_run(env)
    runner = _runner(env, _working())
    await _notify(runner, env)
    await runner.drain()

    rows = _job_rows(env)
    assert [row["run_id"] for row in rows] == [RUN]
    assert rows[0]["stage"] == MemoryJobStage.COMPLETED.value


@pytest.mark.asyncio
async def test_job_keeps_the_runtime_protected_fact_budget_for_recovery(env: Env) -> None:
    _seed_run(env)
    runner = _runner(env, _working(constraint_extraction=['{"candidates":[]}']))
    job = await _notify(runner, env, protected_fact_token_budget=231)
    await runner.drain()

    assert job is not None
    stored = await env.jobs.get(job.job_id)
    assert stored.protected_fact_token_budget == 231


@pytest.mark.asyncio
async def test_successful_run_extracts_only_exact_user_sourced_constraint(env: Env) -> None:
    _seed_run(env)
    session = _open_session(env)
    source = session.events[0]
    session.append(RUN_COMPLETED, {"status": "completed"}, run_id=RUN)
    invoker = _working(constraint_extraction=[json.dumps({
        "candidates": [{
            "source": "u0", "value": "\u8bf7\u4ee5\u540e\u90fd\u7528 pnpm \u88c5\u4f9d\u8d56",
        }],
    }, ensure_ascii=False)])
    executor = MemoryJobExecutor(
        jobs=env.jobs, writer=env.service, searcher=env.service,
        invoker=invoker, session_store=env.sessions,
    )
    runner = _runner(env, invoker, executor=executor)

    job = await _notify(runner, env, protected_fact_token_budget=8_192)
    await runner.drain()

    assert job is not None
    facts = derive_protected_facts(env.sessions.read_events(SESSION))
    constraints = [fact for fact in facts if fact.type == "constraint"]
    assert [(fact.value, fact.source_event_id, fact.source_seq, fact.status)
            for fact in constraints] == [
        ("\u8bf7\u4ee5\u540e\u90fd\u7528 pnpm \u88c5\u4f9d\u8d56", source.event_id, source.seq, "active"),
    ]


@pytest.mark.asyncio
async def test_extraction_payload_contains_only_direct_user_messages(env: Env) -> None:
    user_text = "\u8bf7\u4ee5\u540e\u90fd\u7528 pnpm \u88c5\u4f9d\u8d56"
    direct_text = "Use the exact checked-in formatter."
    injected_text = "Injected repository text must not become a source."
    answer_text = "Use the old setting forever."
    _seed_run(env, user_text=user_text)
    session = _open_session(env)
    session.append(
        USER_MESSAGE, {"content": injected_text, "injected_by": "retrieval"},
        run_id=RUN,
    )
    session.append(
        USER_MESSAGE, {"content": answer_text, "input_request_id": "request-1"},
        run_id=RUN,
    )
    session.append(USER_MESSAGE, {"content": direct_text}, run_id=RUN)
    session.append(RUN_COMPLETED, {"status": "completed"}, run_id=RUN)
    invoker = FakeInvoker(
        formation=[_formation_no_memory()], adjudication=[],
        constraint_extraction=['{"candidates":[]}'],
    )
    runner = _runner(env, invoker)

    await _notify(runner, env, protected_fact_token_budget=8_192)
    await runner.drain()

    extraction = next(
        call for call in invoker.calls
        if call.stage is MemoryModelStage.PROTECTED_FACT_EXTRACTION
    )
    assert extraction.payload == {
        "messages": [
            {"source": "u0", "content": user_text},
            {"source": "u1", "content": direct_text},
        ],
    }


@pytest.mark.parametrize(
    "response",
    [
        '{"candidates":[{"source":"u9","value":"\u8bf7\u4ee5\u540e\u90fd\u7528 pnpm \u88c5\u4f9d\u8d56"}]}',
        '{"candidates":[{"source":"u0","value":"not in the source"}]}',
        '{"candidates":[{"source":"u0","value":"pnpm","supersedes":"fact-id"}]}',
        "not-json",
    ],
)
@pytest.mark.asyncio
async def test_invalid_extraction_output_isolated_from_memory_v2(
    env: Env, response: str,
) -> None:
    _seed_run(env)
    _open_session(env).append(
        RUN_COMPLETED, {"status": "completed"}, run_id=RUN,
    )
    invoker = FakeInvoker(
        formation=[_formation_no_memory()], adjudication=[],
        constraint_extraction=[response],
    )
    runner = _runner(env, invoker)

    await _notify(runner, env, protected_fact_token_budget=8_192)
    await runner.drain()

    facts = derive_protected_facts(env.sessions.read_events(SESSION))
    assert not [fact for fact in facts if fact.type == "constraint"]
    assert [call.stage for call in invoker.calls] == [
        MemoryModelStage.PROTECTED_FACT_EXTRACTION, MemoryModelStage.FORMATION,
    ]
    assert _job_rows(env)[0]["stage"] == MemoryJobStage.COMPLETED.value


@pytest.mark.asyncio
async def test_extraction_provider_error_does_not_stop_memory_v2(env: Env) -> None:
    _seed_run(env)
    _open_session(env).append(
        RUN_COMPLETED, {"status": "completed"}, run_id=RUN,
    )
    invoker = FakeInvoker(
        formation=[_formation_candidate()], adjudication=[_add_verdict()],
        constraint_extraction=[RuntimeError("provider unavailable")],
    )
    runner = _runner(env, invoker)

    await _notify(runner, env, protected_fact_token_budget=8_192)
    await runner.drain()

    facts = derive_protected_facts(env.sessions.read_events(SESSION))
    assert not [fact for fact in facts if fact.type == "constraint"]
    assert _job_rows(env)[0]["outcome"] == MemoryJobOutcome.COMMITTED.value
    assert len(_memory_rows(env)) == 1
    assert [call.stage for call in invoker.calls] == [
        MemoryModelStage.PROTECTED_FACT_EXTRACTION,
        MemoryModelStage.FORMATION,
        MemoryModelStage.ADJUDICATION,
    ]


@pytest.mark.asyncio
async def test_no_memory_still_runs_protected_fact_extraction_first(env: Env) -> None:
    value = "\u8bf7\u4ee5\u540e\u90fd\u7528 pnpm \u88c5\u4f9d\u8d56"
    _seed_run(env, user_text=value)
    source = env.sessions.read_events(SESSION)[env.marks[(SESSION, RUN)]]
    _open_session(env).append(
        RUN_COMPLETED, {"status": "completed"}, run_id=RUN,
    )
    extraction = json.dumps({
        "candidates": [{"source": "u0", "value": value}],
    })
    invoker = FakeInvoker(
        formation=[_formation_no_memory()], adjudication=[],
        constraint_extraction=[extraction],
    )
    runner = _runner(env, invoker)

    await _notify(runner, env, protected_fact_token_budget=8_192)
    await runner.drain()

    facts = [fact for fact in derive_protected_facts(
        env.sessions.read_events(SESSION),
    ) if fact.type == "constraint"]
    assert [(fact.value, fact.source_event_id) for fact in facts] == [
        (value, source.event_id),
    ]
    assert [call.stage for call in invoker.calls] == [
        MemoryModelStage.PROTECTED_FACT_EXTRACTION, MemoryModelStage.FORMATION,
    ]
    assert _job_rows(env)[0]["outcome"] == MemoryJobOutcome.NO_WRITE.value


@pytest.mark.asyncio
async def test_job_without_durable_run_completed_skips_extraction(env: Env) -> None:
    _seed_run(env)
    invoker = FakeInvoker(formation=[_formation_no_memory()], adjudication=[])
    runner = _runner(env, invoker)

    await _notify(runner, env, protected_fact_token_budget=8_192)
    await runner.drain()

    assert [call.stage for call in invoker.calls] == [MemoryModelStage.FORMATION]
    assert not any(
        fact.type == "constraint"
        for fact in derive_protected_facts(env.sessions.read_events(SESSION))
    )


@pytest.mark.parametrize("budget_delta", [0, -1], ids=["fits-exactly", "one-token-short"])
@pytest.mark.asyncio
async def test_extraction_uses_the_exact_protected_fact_budget(
    env: Env, budget_delta: int,
) -> None:
    value = "\u8bf7\u4ee5\u540e\u90fd\u7528 pnpm \u88c5\u4f9d\u8d56"
    _seed_run(env, user_text=value)
    session = _open_session(env)
    session.append(RUN_COMPLETED, {"status": "completed"}, run_id=RUN)
    source = next(
        event for event in env.sessions.read_events(SESSION)
        if event.type == USER_MESSAGE and event.data.get("content") == value
    )
    events = env.sessions.read_events(SESSION)
    fact_data = build_protected_fact_data(
        events, session_id=SESSION, fact_type="constraint", value=value,
        source_event_id=source.event_id,
    )
    tokens = preview_constraint_registration(
        events, session_id=SESSION, fact_data=fact_data,
    ).estimated_tokens_after
    assert tokens > 0
    invoker = FakeInvoker(
        formation=[_formation_no_memory()], adjudication=[],
        constraint_extraction=[json.dumps({
            "candidates": [{"source": "u0", "value": value}],
        })],
    )
    runner = _runner(env, invoker)

    await _notify(
        runner, env, protected_fact_token_budget=tokens + budget_delta,
    )
    await runner.drain()

    constraints = [
        fact for fact in derive_protected_facts(env.sessions.read_events(SESSION))
        if fact.type == "constraint"
    ]
    assert bool(constraints) is (budget_delta == 0)
    assert _job_rows(env)[0]["stage"] == MemoryJobStage.COMPLETED.value


@pytest.mark.asyncio
async def test_exact_active_constraint_duplicate_adds_no_second_event(env: Env) -> None:
    value = "\u8bf7\u4ee5\u540e\u90fd\u7528 pnpm \u88c5\u4f9d\u8d56"
    session = Session.start(env.sessions, session_id=SESSION)
    old_source = session.append(USER_MESSAGE, {"content": value})
    session.register_protected_fact(
        fact_type="constraint", value=value, source_event_id=old_source.event_id,
    )
    mark = session.mark()
    env.marks[(SESSION, RUN)] = mark
    session.append(USER_MESSAGE, {"content": value})
    session.append(RUN_STARTED, {"turn_index": 1}, run_id=RUN)
    session.append(MODEL_COMPLETED, {"content": "Understood."}, run_id=RUN)
    session.append(RUN_COMPLETED, {"status": "completed"}, run_id=RUN)
    fact_events_before = [
        event for event in env.sessions.read_events(SESSION)
        if event.type == TASK_PROTECTED_FACT
    ]
    invoker = FakeInvoker(
        formation=[_formation_no_memory()], adjudication=[],
        constraint_extraction=[json.dumps({
            "candidates": [{"source": "u0", "value": value}],
        })],
    )
    runner = _runner(env, invoker)

    await _notify(runner, env, protected_fact_token_budget=8_192)
    await runner.drain()

    fact_events_after = [
        event for event in env.sessions.read_events(SESSION)
        if event.type == TASK_PROTECTED_FACT
    ]
    assert fact_events_after == fact_events_before


@pytest.mark.asyncio
async def test_seq_conflict_reloads_before_registering_extracted_constraint(
    env: Env, monkeypatch: pytest.MonkeyPatch,
) -> None:
    value = "\u8bf7\u4ee5\u540e\u90fd\u7528 pnpm \u88c5\u4f9d\u8d56"
    _seed_run(env, user_text=value)
    _open_session(env).append(
        RUN_COMPLETED, {"status": "completed"}, run_id=RUN,
    )
    source = next(
        event for event in env.sessions.read_events(SESSION)
        if event.type == USER_MESSAGE and event.data.get("content") == value
    )
    invoker = FakeInvoker(
        formation=[_formation_no_memory()], adjudication=[],
        constraint_extraction=[json.dumps({
            "candidates": [{"source": "u0", "value": value}],
        })],
    )
    original = Session.register_protected_fact
    raced = False

    def append_after_concurrent_input(session, **kwargs):
        nonlocal raced
        if not raced:
            raced = True
            Session.append_event(
                env.sessions, SESSION, USER_MESSAGE,
                {"content": "A new message arrived during registration."},
            )
        return original(session, **kwargs)

    monkeypatch.setattr(Session, "register_protected_fact", append_after_concurrent_input)
    runner = _runner(env, invoker)

    await _notify(runner, env, protected_fact_token_budget=8_192)
    await runner.drain()

    events = env.sessions.read_events(SESSION)
    constraints = [fact for fact in derive_protected_facts(events) if fact.type == "constraint"]
    assert len(constraints) == 1
    assert constraints[0].source_event_id == source.event_id
    fact_event = next(
        event for event in events
        if event.type == TASK_PROTECTED_FACT
        and event.data["fact_id"] == constraints[0].fact_id
    )
    assert fact_event.seq > max(event.seq for event in events if event.event_id != fact_event.event_id)
    assert raced


@pytest.mark.parametrize(
    "kill_case",
    ["after-candidates-saved", "after-fact-appended"],
)
@pytest.mark.asyncio
async def test_hard_kill_recovery_reuses_saved_candidates_without_duplicate_facts(
    tmp_path: Path, kill_case: str,
) -> None:
    session_id = f"protected-fact-recovery-{kill_case}"
    run_id = "run-protected-fact-recovery"
    database = tmp_path / "memory-v2.db"
    sessions = JsonlSessionStore(tmp_path / "sessions")
    session = Session.start(sessions, session_id=session_id)
    user_text = "\u8bf7\u4ee5\u540e\u90fd\u7528 pnpm \u88c5\u4f9d\u8d56"
    source = session.append(USER_MESSAGE, {"content": user_text})
    session.append(RUN_STARTED, {"turn_index": 1}, run_id=run_id)
    session.append(MODEL_COMPLETED, {"content": "Understood."}, run_id=run_id)
    session.append(RUN_COMPLETED, {"status": "completed"}, run_id=run_id)

    records = SqliteMemoryV2Store(database)
    await records.initialize()
    jobs = MemoryV2JobStore(database)
    await jobs.initialize()
    job = await jobs.enqueue(
        idempotency_key=f"memory-v2:{run_id}",
        session_id=session_id,
        run_id=run_id,
        protected_fact_token_budget=8_192,
    )
    child = Path(__file__).with_name("_protected_fact_extraction_kill_child.py")
    child_env = dict(os.environ)
    child_env["PYTHONUTF8"] = "1"
    process = await asyncio.create_subprocess_exec(
        sys.executable,
        str(child),
        str(tmp_path),
        kill_case,
        session_id,
        cwd=Path(__file__).resolve().parents[3],
        env=child_env,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    barrier = "CANDIDATES_SAVED" if kill_case == "after-candidates-saved" else "FACT_APPENDED"
    reached_barrier = False
    output: list[bytes] = []
    try:
        deadline = asyncio.get_running_loop().time() + 30
        while asyncio.get_running_loop().time() < deadline:
            remaining = deadline - asyncio.get_running_loop().time()
            try:
                line = await asyncio.wait_for(
                    process.stdout.readline(), timeout=remaining,
                )
            except TimeoutError:
                break
            if not line:
                break
            output.append(line)
            if line.rstrip(b"\r\n") == barrier.encode():
                reached_barrier = True
                break
        if not reached_barrier:
            if process.returncode is None:
                process.kill()
            await asyncio.wait_for(process.wait(), timeout=10)
            stdout = await process.stdout.read()
            stderr = await process.stderr.read()
            raise AssertionError(
                f"child did not reach {barrier}: rc={process.returncode}, "
                f"output={output!r}, stdout={stdout!r}, stderr={stderr!r}"
            )

        facts_at_barrier = [
            fact for fact in derive_protected_facts(sessions.read_events(session_id))
            if fact.type == "constraint"
        ]
        if kill_case == "after-candidates-saved":
            assert facts_at_barrier == []
        else:
            assert len(facts_at_barrier) == 1
            assert facts_at_barrier[0].source_event_id == source.event_id

        process.kill()
        await asyncio.wait_for(process.wait(), timeout=10)
        await process.stdout.read()
        await process.stderr.read()
        assert process.returncode not in (None, 0)
    finally:
        if process.returncode is None:
            process.kill()
            await asyncio.wait_for(process.wait(), timeout=10)
            await process.stdout.read()
            await process.stderr.read()

    restarted_jobs = MemoryV2JobStore(database)
    await restarted_jobs.initialize()
    recovered = await restarted_jobs.claim(
        worker_id="recovery-worker",
        now=datetime.now(UTC) + timedelta(hours=1),
    )
    assert recovered is not None and recovered.job_id == job.job_id

    class RecoveryInvoker:
        def __init__(self) -> None:
            self.stages: list[MemoryModelStage] = []

        async def __call__(self, call: MemoryModelCall) -> str:
            self.stages.append(call.stage)
            if call.stage is MemoryModelStage.PROTECTED_FACT_EXTRACTION:
                raise AssertionError("ready extraction output must be reused")
            if call.stage is MemoryModelStage.FORMATION:
                return _formation_no_memory()
            raise AssertionError(f"unexpected model stage: {call.stage.value}")

    invoker = RecoveryInvoker()
    service = MemoryV2Service(records)
    executor = MemoryJobExecutor(
        jobs=restarted_jobs,
        writer=service,
        searcher=service,
        invoker=invoker,
        session_store=sessions,
    )
    result = await executor.run(
        recovered,
        worker_id="recovery-worker",
        run_events=sessions.read_events(session_id),
        roles=_roles(),
    )

    facts = [
        fact for fact in derive_protected_facts(sessions.read_events(session_id))
        if fact.type == "constraint"
    ]
    assert len(facts) == 1
    assert facts[0].value == user_text
    assert facts[0].source_event_id == source.event_id
    assert invoker.stages == [MemoryModelStage.FORMATION]
    assert result is not None and result.stage is MemoryJobStage.COMPLETED
    persisted = await restarted_jobs.get(job.job_id)
    assert persisted.protected_fact_extraction_state.value == "done"
    assert persisted.protected_fact_extraction_candidates is None


@pytest.mark.asyncio
async def test_two_runs_in_one_session_are_two_jobs(env: Env) -> None:
    """同一会话的两轮各自一个 job：两条 job 的 `session_id` 相同，只有 `run_id` 能区分。"""
    _seed_run(env, run_id="run-1")
    _seed_run(env, run_id="run-2")
    runner = _runner(env, _working(calls=2))
    await _notify(runner, env, run_id="run-1")
    await _notify(runner, env, run_id="run-2")
    await runner.drain()

    assert sorted(row["run_id"] for row in _job_rows(env)) == ["run-1", "run-2"]


@pytest.mark.asyncio
async def test_jobs_and_records_carry_no_identity_dimension(env: Env) -> None:
    """#1495 第 6 步：job 与记录都不再有归属列。

    曾经这里钉的是"job 的归属取可信身份、不取调用方自述"。现在**没有归属可言**——
    把身份上下文换成一个非常见值，落到盘上的 job 与记录里也不能出现它（AC3：活路径
    不再传播旧三元键）。这条同时挡住"有人悄悄把 owner_id 加回来当替身"。
    """
    _seed_run(env)
    token = set_identity_context(
        IdentityContext(tenant_id="tenant-z", user_id="user-z", scopes=["user"]))
    try:
        runner = _runner(env, _working())
        await _notify(runner, env)
        await runner.drain()
    finally:
        identity_context_var.reset(token)

    retired = ("tenant_id", "user_id", "project_id", "scope")
    for row in (_job_rows(env)[0], _memory_rows(env)[0]):
        for name in retired:
            assert name not in row, name


@pytest.mark.parametrize(
    ("case", "overrides", "runner_kwargs"),
    [
        ("cancelled", {"terminal_status": "cancelled"}, {}),
        ("orphaned", {"terminal_status": "orphaned"}, {}),
        ("unsupported_failure", {"terminal_status": "failed"}, {}),
        ("no_user_input", {"events": []}, {}),
        ("globally_disabled", {}, {"extraction_enabled": False}),
    ],
)
@pytest.mark.asyncio
async def test_ineligible_shapes_enqueue_nothing(env: Env, case: str, overrides: dict,
                                                 runner_kwargs: dict) -> None:
    """AC1 的另一半：被排除的终态**零入队、零写入**（不是"入队了但没写"）。"""
    _seed_run(env)
    runner = _runner(env, **runner_kwargs)
    result = await _notify(runner, env, **overrides)
    await runner.drain()

    assert result is None, case
    assert _job_rows(env) == [], case
    assert _memory_rows(env) == [], case


@pytest.mark.asyncio
async def test_opt_out_and_missing_model_reply_enqueue_nothing(env: Env) -> None:
    """两条只看事件内容的不合格形态：逐轮退出标记、以及没有成功的模型回复。"""
    _seed_run(env, session_id="opted-out", opt_out=True)
    _seed_run(env, session_id="no-reply", with_reply=False)
    runner = _runner(env)

    for session_id in ("opted-out", "no-reply"):
        # 事件切片走 `_notify` 的默认口径（= 生产口径）。此前这里自行按 run_id 筛，
        # 在本轮 user 消息不带 run_id 之后会把它筛掉——那条断言仍会通过，但通过的理由
        # 变成了"没有用户输入"，而不是用例声称的"退出标记 / 没有成功回复"。
        assert await _notify(runner, env, session_id=session_id) is None
    await runner.drain()
    assert _job_rows(env) == []


@pytest.mark.asyncio
async def test_durable_extraction_setting_gates_each_subsequent_run(env: Env) -> None:
    await env.service.update_settings(extraction_enabled=False)
    runner = _runner(env, _working(calls=1), memory_v2=env.service)
    try:
        _seed_run(env, run_id="disabled-by-setting")
        assert await _notify(runner, env, run_id="disabled-by-setting") is None
        assert _job_rows(env) == []

        await env.service.update_settings(extraction_enabled=True)
        _seed_run(env, run_id="enabled-by-setting")
        assert await _notify(runner, env, run_id="enabled-by-setting") is not None
        await runner.drain()
        assert len(_job_rows(env)) == 1
        assert len(_memory_rows(env)) == 1
    finally:
        await runner.aclose()


@pytest.mark.asyncio
async def test_durable_fallback_setting_is_read_per_job_and_reaches_the_executor(env: Env) -> None:
    """#1039：降级开关同样是**每 job 运行时读**（不是构造期烘死），并透传给执行器。

    与 `extraction_enabled` 同链（`memory_v2.get_settings`），但读点在**执行时**：
    开关改变后，先入队后执行的 job 走的是新值——这正是"运行时生效"的含义。
    """
    await env.service.update_settings(fallback_enabled=False)

    seen: list[bool] = []

    class _RecordingExecutor:
        async def run(self, job, *, worker_id, **kwargs):
            seen.append(kwargs["fallback_enabled"])
            # 终结本 job：按用户串行的认领锁要放掉，第二个 job 才跑得起来。
            await env.jobs.transition(
                job_id=job.job_id, worker_id=worker_id,
                stage=MemoryJobStage.DEGRADED, state={"phase": "test"},
                reason="recording-only",
            )

    runner = _runner(env, executor=_RecordingExecutor(), memory_v2=env.service)
    _seed_run(env, run_id="read-the-setting")
    assert await _notify(runner, env, run_id="read-the-setting") is not None
    await runner.drain()
    assert seen == [False]

    await env.service.update_settings(fallback_enabled=True)
    _seed_run(env, run_id="re-read-the-setting")
    await _notify(runner, env, run_id="re-read-the-setting")
    await runner.drain()
    assert seen == [False, True]


@pytest.mark.asyncio
async def test_an_unreadable_settings_store_fails_closed_without_failing_the_job(
    env: Env,
) -> None:
    """#1039：读每 job 设置失败 ⇒ fail-closed（本次按"关"处理）+ **不**把 job 判成失败。

    治理口径：读取失败意味着没有可确认的存储偏好；在用户可能已明确关掉开关的前提下，一次
    读取抖动**不得**把开关翻回开（记忆内容可能因此外泄到备用 provider）。故按"关"处理——这
    正是 #1039 之前的保守行为，任务仍以终态收口，下一轮 job 读到设置即恢复。

    桩按调用序号分派：入队资格那次读（`notify_run_finished` 里读 `extraction_enabled`）成功，
    执行期那次读失败。`seen == [False]` 同时证明两件事——执行器被调到（未 JOB_FAILED）且
    拿到 fail-closed 的 False。
    """
    seen: list[bool] = []

    class _RecordingExecutor:
        async def run(self, job, *, worker_id, **kwargs):
            seen.append(kwargs["fallback_enabled"])
            await env.jobs.transition(
                job_id=job.job_id, worker_id=worker_id,
                stage=MemoryJobStage.DEGRADED, state={"phase": "test"},
                reason="recording-only",
            )

    class _FlakySettings:
        """第 1 次读（入队资格）成功；此后（执行期）失败。"""

        def __init__(self) -> None:
            self.calls = 0

        async def get_settings(self):
            self.calls += 1
            if self.calls == 1:
                return await env.service.get_settings()
            raise RuntimeError("settings store unavailable")

    runner = _runner(env, executor=_RecordingExecutor(), memory_v2=_FlakySettings())
    _seed_run(env, run_id="unreadable-settings")
    assert await _notify(runner, env, run_id="unreadable-settings") is not None
    await runner.drain()

    assert seen == [False]


# --------------------------------------------------------------------------------------
# 2. 新鲜路径：入队 → 服务循环 → 写盘 → 事件（R12 / AC10）
# --------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_notify_then_pump_writes_one_memory_and_one_update_event(env: Env) -> None:
    """端到端：切片从**会话日志**重建（否则候选的 `e1` 解析不到 ⇒ 零写入）。"""
    _seed_run(env)
    runner = _runner(env, FakeInvoker(
        formation=[_formation_candidate()], adjudication=[_add_verdict()]))
    await _notify(runner, env)
    await runner.drain()

    records = _memory_rows(env)
    assert len(records) == 1
    assert "user_id" not in records[0]  # #1495：没有归属列
    assert _job_rows(env)[0]["outcome"] == MemoryJobOutcome.COMMITTED.value

    appended = [event for event in env.sessions.read_events(SESSION)
                if event.type == MEMORY_UPDATED]
    assert len(appended) == 1
    assert appended[0].run_id == RUN
    assert appended[0].data["count"] == 1
    assert appended[0].data["memory_ids"] == [records[0]["memory_id"]]


@pytest.mark.asyncio
async def test_no_memory_completes_without_an_update_event(env: Env) -> None:
    """AC2：`NO_MEMORY` 是**安静**成功——终态成功、零记录、不发事件。"""
    _seed_run(env)
    runner = _runner(env, FakeInvoker(formation=[_formation_no_memory()], adjudication=[]))
    await _notify(runner, env)
    await runner.drain()

    row = _job_rows(env)[0]
    assert row["stage"] == MemoryJobStage.COMPLETED.value
    assert row["outcome"] == MemoryJobOutcome.NO_WRITE.value
    assert _memory_rows(env) == []
    assert [event for event in env.sessions.read_events(SESSION)
            if event.type == MEMORY_UPDATED] == []


@pytest.mark.asyncio
async def test_the_visible_answer_does_not_wait_for_formation(env: Env) -> None:
    """AC10：形成被卡住时 `notify_run_finished` 仍必须返回。

    判据就是"它返回了"——若入队与执行没分开，这个 `wait_for` 会超时。顺带钉住
    `aclose` 是有界的（形成卡住时它不能无限等）。
    """
    _seed_run(env)

    class BlockedInvoker:
        def __init__(self) -> None:
            self.entered = asyncio.Event()

        async def __call__(self, call: MemoryModelCall) -> str:
            self.entered.set()
            await asyncio.Event().wait()   # 永不返回：模拟一个很慢的记忆模型
            raise AssertionError("unreachable")

    invoker = BlockedInvoker()
    runner = _runner(env, invoker)

    job = await asyncio.wait_for(_notify(runner, env), timeout=2.0)
    assert job is not None, "the job must be persisted before the answer is released"
    # 后台确实已经跑起来了（否则下一条断言只是"什么都没发生"）。
    await asyncio.wait_for(invoker.entered.wait(), timeout=2.0)

    await asyncio.wait_for(runner.aclose(timeout_seconds=0.5), timeout=5.0)


@pytest.mark.asyncio
async def test_a_job_enqueued_while_the_pump_scans_idle_is_not_lost(
    env: Env, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """泵在 `_idle_delay` 的 `await` 窗口里入队，job 不得被留在 QUEUED（#1739 探针 B）。

    `_idle_delay` 的扫描走 `asyncio.to_thread`，是一段真实让出事件循环的 `await`。扫描
    期间 `_schedule` 看到泵还没退出、只置 `_dirty`；若 `_pump` 在 `delay is None` 时直接
    `return` 而不再看一眼脏标记，新入队的 job 就没人认领，而 `drain()` 也会把它当成已收干净。
    """
    _seed_run(env)
    runner = _runner(env, FakeInvoker(
        formation=[_formation_candidate()], adjudication=[_add_verdict()]))
    original_idle = runner._idle_delay
    scanned = asyncio.Event()
    release = asyncio.Event()

    async def slow_idle():
        delay = await original_idle()
        scanned.set()
        await release.wait()
        return delay

    monkeypatch.setattr(runner, "_idle_delay", slow_idle)
    try:
        runner._schedule()
        await asyncio.wait_for(scanned.wait(), timeout=2.0)
        job = await _notify(runner, env)
        assert job is not None
        release.set()
        await asyncio.wait_for(runner.drain(), timeout=5.0)

        latest = await env.jobs.get(job.job_id)
        assert latest.stage == MemoryJobStage.COMPLETED, (
            "泵在空闲扫描期间被叫醒却丢了这次唤醒：job 还停在 " + latest.stage.value
        )
        assert latest.outcome == MemoryJobOutcome.COMMITTED
        assert len(_memory_rows(env)) == 1
    finally:
        release.set()
        await asyncio.wait_for(runner.aclose(timeout_seconds=0.5), timeout=5.0)


# --------------------------------------------------------------------------------------
# 3. 恢复（AC6 的入队窗口 / 迁移前旧行）
# --------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_a_job_persisted_before_a_crash_recovers_from_the_log(env: Env) -> None:
    """AC6 的第一个 kill 窗口：入队之后进程死掉 ⇒ 下一次启动把它跑完。

    直接 `enqueue` 模拟"还来不及跑就没了"，然后用一个**新建的** runner 做启动期恢复。
    """
    _seed_run(env)
    await env.jobs.enqueue(
        idempotency_key=idempotency_key(RUN),
        session_id=SESSION, run_id=RUN)

    runner = _runner(env, _working())
    assert await runner.recover() == 1
    await runner.drain()

    assert len(_memory_rows(env)) == 1
    assert _job_rows(env)[0]["stage"] == MemoryJobStage.COMPLETED.value


@pytest.mark.asyncio
async def test_a_run_that_vanished_from_the_log_degrades_instead_of_looping(env: Env) -> None:
    """切不出事件切片 ⇒ 降级终态（不是"留着下次再试"）。

    留着会让服务循环每轮认领它、每轮再失败一次：僵尸 job 空转并堵住队列。所以判据有两条——
    终态是 DEGRADED + `run_events_unavailable`，**且**再 `recover()` 一次不会又认领到它。
    """
    runner = _runner(env)  # 不该被调用（默认替身被调用即响亮失败）
    await env.jobs.enqueue(
        idempotency_key=idempotency_key(RUN),
        session_id="never-written", run_id=RUN)

    assert await runner.recover() == 1
    await runner.drain()

    row = _job_rows(env)[0]
    assert row["stage"] == MemoryJobStage.DEGRADED.value
    assert row["reason"] == DegradedReason.RUN_EVENTS_UNAVAILABLE.value
    assert _memory_rows(env) == []
    assert await runner.recover() == 0, "a terminal job must not be picked up again"


@pytest.mark.asyncio
async def test_a_pre_migration_job_without_run_id_degrades(env: Env) -> None:
    """T7 之前入队的行没有 `run_id`（迁移补列给 NULL）⇒ 同样收口成降级，而不是空转。"""
    runner = _runner(env)
    await env.jobs.enqueue(
        idempotency_key="legacy",
        session_id=SESSION)

    assert await runner.recover() == 1
    await runner.drain()

    assert _job_rows(env)[0]["reason"] == DegradedReason.RUN_EVENTS_UNAVAILABLE.value


@pytest.mark.asyncio
async def test_an_error_outside_the_executor_contract_degrades_the_job(env: Env) -> None:
    """契约之外的异常（这里是检索层挂掉）必须**收口**，且归因不能借用取不到切片那一条。

    两条理由：留着非终态这个 job 就永远终结不了（AC6 要求收敛到一个终态），而且每次被
    认领都会再烧一次模型调用；归因合并会让"会话日志读不出来"与"检索层坏了"在观测上
    无从区分，而这两件事的处置方向正好相反。
    """

    class ExplodingSearcher:
        async def search(self, query, *, limit):
            raise RuntimeError("the search layer is down")

    _seed_run(env)
    invoker = _working()
    runner = _runner(env, invoker, executor=MemoryJobExecutor(
        jobs=env.jobs, writer=env.service, searcher=ExplodingSearcher(), invoker=invoker))
    await _notify(runner, env)
    await runner.drain()

    row = _job_rows(env)[0]
    assert row["stage"] == MemoryJobStage.DEGRADED.value
    assert row["reason"] == DegradedReason.JOB_FAILED.value
    assert _memory_rows(env) == []
    assert invoker.calls == [], "检索先坏了，就不该再有模型调用"


# --------------------------------------------------------------------------------------
# 4. R11 全局并发
# --------------------------------------------------------------------------------------


class ConcurrencyProbe:
    """把"同时在飞几个"变成**确定**读数：等到 `expect` 个调用同时在飞才放行。

    用固定时长睡眠的版本是**量不准的仪器**：0.02 秒比一次 SQLite 往返还短，于是任务之间
    几乎不重叠，测出来的峰值（实测 2）远小于真实上限。那读数是"仪器不够灵"，会被误读成
    "并发被限住了"。等到齐再走，`peak` 就只由上限决定。

    等不到齐时按 `timeout` 放行而不是死等：上限若真的小于 `expect`，用例要在有限时间内
    **失败**（`peak < expect`），而不是挂住。
    """

    def __init__(self, *, expect: int, timeout: float = 1.0) -> None:
        self._expect = expect
        self._timeout = timeout
        self._reached = asyncio.Event()
        self.live = 0
        self.peak = 0

    async def __call__(self, call: MemoryModelCall) -> str:
        self.live += 1
        self.peak = max(self.peak, self.live)
        if self.live >= self._expect:
            self._reached.set()
        else:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(self._reached.wait(), timeout=self._timeout)
        try:
            return _formation_candidate() if call.stage is MemoryModelStage.FORMATION \
                else _add_verdict()
        finally:
            self.live -= 1


async def _seed_independent_jobs(env: Env, count: int) -> None:
    """`count` 条互不干扰的待办：**不同用户**（否则 R11 的按用户串行会把它们排成一条线）。

    同一条会话里放 `count` 轮——`run_id` 不同即可，会话日志是共用的那条路径，正好也压一下
    "按 run 切切片"在多轮会话上的正确性。身份在 `enqueue` 上显式给，不走请求上下文。
    """
    session_id = "session-conc"
    for index in range(count):
        _seed_run(env, session_id=session_id, run_id=f"run-{index}")
        await env.jobs.enqueue(
            idempotency_key=idempotency_key(f"run-{index}"),
            session_id=session_id, run_id=f"run-{index}")


@pytest.mark.asyncio
async def test_global_concurrency_defaults_to_four(env: Env) -> None:
    """R11 的默认值：不传就是 4——**夹在两边的判别性断言**。

    `peak > 1` 排除"泵写成串行"（那种实现让上限静默退化成 1，而 `Semaphore` 永不竞争）；
    `peak == 4` 排除"没有上限"。只断一侧的实现都能蒙过去。
    """
    await _seed_independent_jobs(env, 8)
    probe = ConcurrencyProbe(expect=DEFAULT_MAX_CONCURRENCY)
    runner = _runner(env, probe)
    assert await runner.recover() == 8
    await runner.drain()

    assert probe.peak == DEFAULT_MAX_CONCURRENCY == 4
    assert len(_memory_rows(env)) == 8


@pytest.mark.asyncio
async def test_global_concurrency_is_configurable(env: Env) -> None:
    """R11 的"configurable"：传 2 就真的是 2（不是"传了但没人读"）。"""
    await _seed_independent_jobs(env, 6)
    probe = ConcurrencyProbe(expect=2)
    runner = _runner(env, probe, max_concurrency=2)
    await runner.recover()
    await runner.drain()

    assert probe.peak == 2
    assert len(_memory_rows(env)) == 6


@pytest.mark.asyncio
async def test_a_zero_concurrency_limit_is_rejected(env: Env) -> None:
    """0 会让"所有 job 都拿不到槽位"变成静默的永不执行，必须在构造期响亮失败。"""
    with pytest.raises(ValueError):
        _runner(env, max_concurrency=0)


# --------------------------------------------------------------------------------------
# 5. 事件出口：seq 必须按**盘上现状**取（否则事件静默丢失）
# --------------------------------------------------------------------------------------


def test_the_sink_uses_the_seq_that_is_on_disk_now(env: Env) -> None:
    """R12 的 `memory/updated` 不能因为"会话又长了"就丢。

    `Session.append` 用的是它**构造时**算出的计数器，而 store 对撞号是拒写（`SeqConflict`）。
    后台 job 跑完时会话早已可能被新的一轮追加过——所以 sink 每次都得重读。判据是"事件确实
    落进去了、且 seq 是当前的下一个"，用旧快照的实现会撞号（异常被 `executor._emit` 吞掉）
    于是这里读回 0 条。
    """
    _seed_run(env)
    sink = SessionEventSink(env.sessions, SESSION)
    # 拿一个**陈旧**的快照，模拟"job 开始时看到的世界"。
    stale = _open_session(env)
    _open_session(env).append(MODEL_COMPLETED, {"content": "又一轮"})
    _open_session(env).append(MODEL_COMPLETED, {"content": "再一轮"})

    assert len(stale.events) < len(env.sessions.read_events(SESSION)), \
        "the snapshot must really be stale, otherwise this test proves nothing"
    sink.emit(MEMORY_UPDATED, {"count": 1, "memory_ids": ["m-1"], "job_id": "job-1"},
              run_id=RUN)

    events = env.sessions.read_events(SESSION)
    assert [event.seq for event in events] == list(range(len(events))), "no gaps, no clash"
    updates = [event for event in events if event.type == MEMORY_UPDATED]
    assert len(updates) == 1
    assert updates[0].data["job_id"] == "job-1"


def test_the_sink_does_not_resurrect_a_deleted_session(env: Env) -> None:
    """ADR-0036：硬删之后不得重建。sink 只吞 `SeqConflict`（重试条件），不吞这个。"""
    _seed_run(env)
    env.sessions.delete_session(SESSION)
    with pytest.raises(SessionNotFound):
        SessionEventSink(env.sessions, SESSION).emit(MEMORY_UPDATED, {"count": 0})


# --------------------------------------------------------------------------------------
# 6. 真实模型调用器（R10 的两条数字）
# --------------------------------------------------------------------------------------


class FakeChatModel:
    def __init__(self) -> None:
        self.calls: list[tuple[list, dict]] = []
        self.content: object = "{}"

    async def ainvoke(self, messages, **kwargs):
        self.calls.append((messages, kwargs))
        return type("Response", (), {"content": self.content})()


def _call(**overrides) -> MemoryModelCall:
    values: dict = {
        "stage": MemoryModelStage.FORMATION, "role": MemoryModelRole.PRIMARY, "attempt": 1,
        "model": _model_config("senseaudio"), "system_prompt": "SYSTEM",
        "payload": {"a": 1}, "max_output_tokens": 4096, "timeout_seconds": 5.0,
    }
    values.update(overrides)
    return MemoryModelCall(**values)


@pytest.mark.asyncio
async def test_the_invoker_passes_max_tokens_and_the_two_messages() -> None:
    """R10 的"每次调用 4k 输出"必须**真的**进请求参数。

    交付前实测过这条杠杆：`ChatOpenAI` 把它改名成 `max_completion_tokens` 放进请求体，
    而 `model.bind(max_tokens=…)` 那条路读不到——所以这里钉住"走的是调用参数"。
    """
    model = FakeChatModel()
    built: list[ModelConfig] = []

    def factory(config, **kwargs):
        built.append(config)
        return model

    invoker = ChatModelInvoker(factory=factory)
    assert await invoker(_call(max_output_tokens=123)) == "{}"

    messages, kwargs = model.calls[0]
    assert kwargs == {"max_tokens": 123}
    assert [message.content for message in messages] == ["SYSTEM", '{"a": 1}']
    assert len(built) == 1


@pytest.mark.asyncio
async def test_the_invoker_reuses_one_model_per_config() -> None:
    """一次 job 最多 5 次调用；每次都新建会重建 httpx client（连接池 + TLS 握手）。"""
    model = FakeChatModel()
    built: list[ModelConfig] = []
    invoker = ChatModelInvoker(factory=lambda config, **kwargs: (built.append(config), model)[1])

    await invoker(_call())
    await invoker(_call(stage=MemoryModelStage.ADJUDICATION, attempt=2))
    assert len(built) == 1


@pytest.mark.asyncio
async def test_the_invoker_turns_a_slow_call_into_a_transient_timeout() -> None:
    """R10 的 120 秒硬截止在**调用边界**上兑现，且必须是**瞬时**错（走 R9 的序列）。"""

    class SlowModel:
        async def ainvoke(self, messages, **kwargs):
            await asyncio.sleep(5.0)

    invoker = ChatModelInvoker(factory=lambda config, **kwargs: SlowModel())
    with pytest.raises(TimeoutError) as failure:
        await invoker(_call(timeout_seconds=0.05))
    assert is_transient_model_error(failure.value)


@pytest.mark.asyncio
async def test_the_invoker_joins_text_only_provider_content_blocks() -> None:
    model = FakeChatModel()
    model.content = [
        {"type": "text", "text": '{"kind":'},
        {"type": "text", "text": '"semantic"}'},
    ]
    invoker = ChatModelInvoker(factory=lambda config, **kwargs: model)

    assert await invoker(_call()) == '{"kind":"semantic"}'


@pytest.mark.asyncio
async def test_the_invoker_rejects_non_text_content() -> None:
    """非文本形状是 provider 没按契约回话（`provider_error`），不是解析失败——两者归因要分开。"""
    model = FakeChatModel()
    model.content = [{"type": "text", "text": "{}"}, {"type": "image"}]
    invoker = ChatModelInvoker(factory=lambda config, **kwargs: model)

    with pytest.raises(TypeError):
        await invoker(_call())


# --------------------------------------------------------------------------------------
# 7. 唤醒时刻（等 lease 到期）
# --------------------------------------------------------------------------------------


class _Job:
    """`_seconds_until_claimable` 只读两个字段，用一个瘦身替身比造整行更清楚。"""

    def __init__(self, *, owner: str | None, expires: str | None) -> None:
        self.lease_owner = owner
        self.lease_expires_at = expires
        self.job_id = "job"


NOW = datetime(2026, 9, 24, 12, 0, 0, tzinfo=UTC)


def test_no_wakeup_without_pending_jobs() -> None:
    assert _seconds_until_claimable([], NOW) is None


def test_wakeup_happens_at_the_earliest_expiry() -> None:
    """取最早的一条：晚的那条那时自然也被同一轮认领走。"""
    pending = [
        _Job(owner="dead-1", expires=(NOW + timedelta(seconds=90)).isoformat()),
        _Job(owner="dead-2", expires=(NOW + timedelta(seconds=30)).isoformat()),
    ]
    assert _seconds_until_claimable(pending, NOW) == pytest.approx(30.0)


def test_no_wakeup_when_nothing_is_waiting_on_a_lease() -> None:
    """无属主（或已到期）的行意味着"被**按用户串行**挡住"——等时间是白等。

    那种情况由同用户那个在途 job 的终结来解除，而它终结时本进程的泵会自己再跑一轮。
    """
    pending = [
        _Job(owner=None, expires=None),
        _Job(owner="live", expires=(NOW - timedelta(seconds=5)).isoformat()),
    ]
    assert _seconds_until_claimable(pending, NOW) is None


# --------------------------------------------------------------------------------------
# 5. run 切片：本轮用户发言在日志里**不带 run_id**（T7b 实测修正）
# --------------------------------------------------------------------------------------


def test_the_users_own_message_lands_in_the_run_slice(env: Env) -> None:
    """本轮用户发言必须在 `run_events` 里、并且**拿到别名**。

    判据取别名而不是"文本出现过"：那句话同时在 `earlier_messages` 里（投影会截最近 8 条
    user/assistant 消息），文本断言分不出"被当成本轮输入"与"被当成历史"。只有别名集合
    能分——别名只发给 `run_events`，而 R6 要求 USER/profile 事实必须有可解析的用户证据，
    所以别名缺失等于"用户事实结构上写不出来"，而全链路不报错（与 T6b 的 `event_id`
    缺失同一类静默失效）。
    """
    _seed_run(env)
    events = env.sessions.read_events(SESSION)
    user_event = next(event for event in events if event.type == USER_MESSAGE)
    assert user_event.run_id is None, (
        "生产事实：`_drive` 先写 user 消息、再 begin_run，且写它时不传 run_id"
        "（`Session.append` 的 run_id 默认就是 `None`）"
    )

    bounds = run_slice_bounds(events, RUN)
    assert bounds is not None
    start, stop = bounds
    formation = build_formation_input(events[start:stop], history=events[:start])

    assert user_event.event_id in set(formation.refs.values())
    assert [message.role for message in formation.current_run] == ["user", "assistant"]


def test_the_second_runs_slice_starts_at_its_own_user_message(env: Env) -> None:
    """多轮会话：第 2 轮的切片只含它自己的用户发言——不吞掉第 1 轮，也不漏掉自己。

    "向前吞紧邻的、不带 run_id 的 user/message"这条规则到第 2 轮才显出边界：第 1 轮的
    user 消息同样不带 run_id。若停止条件写成"一直向前到没有 user 消息"，两轮会被并成
    一轮（同一句话既当输入又当历史）。
    """
    _seed_run(env, run_id="run-1", user_text="第一轮的话")
    _seed_run(env, run_id="run-2", user_text="第二轮的话")
    events = env.sessions.read_events(SESSION)

    bounds = run_slice_bounds(events, "run-2")
    assert bounds is not None
    start, stop = bounds
    run_events = events[start:stop]

    texts = [event.data["content"] for event in run_events if event.type == USER_MESSAGE]
    assert texts == ["第二轮的话"]
    assert all(event.run_id in (None, "run-2") for event in run_events)
    assert sum(1 for event in events[:start] if event.type == RUN_STARTED) == 1, (
        "第 1 轮整轮都必须算历史（含它的 run/started）"
    )


@pytest.mark.asyncio
async def test_history_is_not_merged_back_into_the_run_events(env: Env) -> None:
    """`_slice` 的第二个返回值是历史——**不能**同时并进本轮事件。

    **这条是变异红证补出来的**（T7b 的 M3：把 `_slice` 改成
    `events[start:stop] + events[:start]`，区间不变、结果全错，而当时 42 条用例全绿）。
    已有三条切片锁只问纯函数 `run_slice_bounds`（"区间是哪一段"），而"第一段里放什么"
    是 `_slice` 的返回值决定的——所以缺口正好落在纯函数与返回值之间。

    为什么要紧：投影只给 `run_events` 发别名，而别名表就是 `policy.select_candidates`
    的**键空间**（"模型能引什么"的唯一开关）。并进去等于把可引证范围从"这一轮"悄悄放宽
    到"整段会话"，而候选文案仍声称证据来自本轮——一门只会更宽松、不会响的证据门
    （T6b 那一课的同族）。
    """
    _seed_run(env, run_id="run-1", user_text="第一轮的话", assistant_text="第一轮的回话")
    _seed_run(env, run_id="run-2", user_text="第二轮的话", assistant_text="第二轮的回话")
    events = env.sessions.read_events(SESSION)
    first_run = {event.event_id for event in events if event.run_id == "run-1"}
    assert first_run, "正控：第 1 轮的事件必须存在，否则这条用例什么都没证"

    runner = _runner(env)
    job = await env.jobs.enqueue(
        idempotency_key="probe-history",
        session_id=SESSION, run_id="run-2")
    run_events, history = await runner._slice(job)

    assert first_run.isdisjoint({event.event_id for event in run_events}), \
        "第 1 轮的事件不得出现在本轮事件里"
    assert first_run & {event.event_id for event in history} == first_run, \
        "第 1 轮整轮都必须算历史（它是上下文，不是本轮输入）"
    assert set(build_formation_input(run_events, history=history).refs.values()) \
        .isdisjoint(first_run), "别名只发给本轮——发到历史上就是把可引证范围放宽到整段会话"


@pytest.mark.parametrize(
    ("event_type", "data", "run_id"),
    [
        (MEMORY_UPDATED, {"count": 1, "memory_ids": ["m-1"], "job_id": "job-prev"}, "run-prev"),
        (
            MEMORY_HUMAN_UPDATED,
            {"count": 1, "memory_ids": ["m-1"], "fingerprints": ["f"], "job_id": "job-prev"},
            "run-prev",
        ),
        (
            MEMORY_HUMAN_BLOCKED,
            {"count": 1, "blocked_ids": ["b-1"], "job_id": "job-prev"},
            "run-prev",
        ),
        (
            MEMORY_DEGRADED,
            {
                "operation": "formation",
                "stage": "forming",
                "reason_code": "provider_error",
                "job_id": "job-prev",
                "attempts": 1,
                "fallback_used": False,
            },
            "run-prev",
        ),
        (TASK_PROTECTED_FACT, None, None),
    ],
)
def test_the_users_own_message_lands_in_the_run_slice_when_a_background_event_interleaves(
    env: Env, event_type: str, data: dict | None, run_id: str | None,
) -> None:
    """`user/message` 与 `run/started` 之间插进后台观测事件时，本轮用户发言仍须在切片里。

    #1739：后台记忆 job 的 `SessionEventSink.emit` 会在这段 `await` 窗口里写
    `memory/updated` / `memory/human_updated`（带上一轮的 `run_id`），运行时自己的
    显式规则手势会写 `task/protected_fact`（`run_id is None`）。切片若只回退一步且只认
    紧邻 `USER_MESSAGE`，本轮用户发言就留在了切片外、拿不到别名 ⇒ 形成安静地
    `NO_MEMORY`（全量负载下 AC6 偶发 "SQLite 只有 2 条" 的机制）。
    """
    session = _open_session(env, SESSION)
    user_text = "请以后都用 pnpm 装依赖"
    user_event = session.append(USER_MESSAGE, {"content": user_text})
    if event_type == TASK_PROTECTED_FACT:
        session.register_protected_fact(
            fact_type="constraint", value=user_text, source_event_id=user_event.event_id,
        )
    else:
        session.append(event_type, data, run_id=run_id)
    session.append(RUN_STARTED, {"turn_index": 1}, run_id=RUN)
    session.append(MODEL_COMPLETED, {"content": "好的"}, run_id=RUN)

    events = env.sessions.read_events(SESSION)
    user_index = next(i for i, event in enumerate(events) if event.event_id == user_event.event_id)
    assert events[user_index + 1].type == event_type, "正控：观测事件确实落在 user/message 之后"

    bounds = run_slice_bounds(events, RUN)
    assert bounds is not None
    start, stop = bounds
    formation = build_formation_input(events[start:stop], history=events[:start])

    assert user_event.event_id in set(formation.refs.values())
    assert [message.role for message in formation.current_run] == ["user", "assistant"]


def test_the_users_own_message_lands_in_the_slice_when_two_observations_interleave(
    env: Env,
) -> None:
    """生产 trace 的真实形状是**连续两条**观测事件（#1739 探针 C：`memory/updated` +
    `memory/human_updated` 紧跟 `user/message`，再才是 `run/started`）。

    单条参数化抓不住"只跳过一步"的退化：把 `while` 改成单步 `if` 后单事件用例仍全绿。
    """
    session = _open_session(env, SESSION)
    user_event = session.append(USER_MESSAGE, {"content": "请以后都用 pnpm 装依赖"})
    session.append(
        MEMORY_UPDATED, {"count": 1, "memory_ids": ["m-1"], "job_id": "job-prev"},
        run_id="run-prev",
    )
    session.append(
        MEMORY_HUMAN_UPDATED,
        {"count": 1, "memory_ids": ["m-1"], "fingerprints": ["f"], "job_id": "job-prev"},
        run_id="run-prev",
    )
    session.append(RUN_STARTED, {"turn_index": 1}, run_id=RUN)
    session.append(MODEL_COMPLETED, {"content": "好的"}, run_id=RUN)

    events = env.sessions.read_events(SESSION)
    user_index = next(i for i, event in enumerate(events) if event.event_id == user_event.event_id)
    assert [event.type for event in events[user_index + 1:user_index + 3]] == [
        MEMORY_UPDATED, MEMORY_HUMAN_UPDATED,
    ], "正控：两条观测事件确实连续落在 user/message 与 run/started 之间"

    bounds = run_slice_bounds(events, RUN)
    assert bounds is not None
    start, stop = bounds
    formation = build_formation_input(events[start:stop], history=events[:start])

    assert user_event.event_id in set(formation.refs.values())
    assert [message.role for message in formation.current_run] == ["user", "assistant"]


def test_run_without_own_user_message_takes_the_last_user_event_before_observations(
    env: Env,
) -> None:
    """已知边界的显式钉：`[孤儿 user, 观测事件, run/started]`（本轮没有自己的 user 消息）。

    仅凭事件类型分不出那条 `user/message` 是本轮自己的还是上一轮崩溃遗留的孤儿；当前规则
    覆盖 #1739 生产形状（本轮 user 消息必先落盘），代价是无本轮 user 消息时会吞下那条
    孤儿。生产服务层的新 run 恒带 `user/message`，故该形态无生产可达路径；钉住它是为了
    让边界可审计，别当成本轮证据。
    """
    session = _open_session(env, SESSION)
    orphan = session.append(USER_MESSAGE, {"content": "上一轮的孤儿发言"})
    session.append(
        MEMORY_UPDATED, {"count": 1, "memory_ids": ["m-1"], "job_id": "job-prev"},
        run_id="run-prev",
    )
    session.append(RUN_STARTED, {"turn_index": 1}, run_id=RUN)
    session.append(MODEL_COMPLETED, {"content": "好的"}, run_id=RUN)

    events = env.sessions.read_events(SESSION)
    bounds = run_slice_bounds(events, RUN)
    assert bounds is not None
    start, _stop = bounds
    assert events[start].event_id == orphan.event_id


def test_the_orphan_user_message_before_this_runs_user_message_is_not_swallowed(
    env: Env,
) -> None:
    """孤儿 `user/message` 与观测事件相邻时仍不得被吞进本轮（T8 S6 的边界不变）。

    `while` 式跳过若把"跳过观测事件"和"跳过 user/message"混在同一个循环里，遇到
    `[孤儿 user, memory/updated, 本轮 user, run/started]` 会把孤儿也吞进来。跳过集只含
    观测事件、遇 `user/message` 即停，所以只吞紧邻的那一条。
    """
    session = _open_session(env, SESSION)
    orphan = session.append(USER_MESSAGE, {"content": "上一轮的孤儿发言"})
    session.append(
        MEMORY_UPDATED,
        {"count": 1, "memory_ids": ["m-1"], "job_id": "job-prev"},
        run_id="run-prev",
    )
    own = session.append(USER_MESSAGE, {"content": "本轮发言"})
    session.append(RUN_STARTED, {"turn_index": 1}, run_id=RUN)
    session.append(MODEL_COMPLETED, {"content": "好的"}, run_id=RUN)

    events = env.sessions.read_events(SESSION)
    bounds = run_slice_bounds(events, RUN)
    assert bounds is not None
    start, stop = bounds
    formation = build_formation_input(events[start:stop], history=events[:start])

    assert own.event_id in set(formation.refs.values())
    assert orphan.event_id not in set(formation.refs.values()), (
        "孤儿 user/message 不得被吞进本轮：它会进 current_run 并拿到别名，被当成本轮证据"
    )


def test_a_run_that_is_not_in_the_log_has_no_bounds(env: Env) -> None:
    """日志里没有这一次 run ⇒ `None`：调用方据此走降级，而不是拿一个错的区间去跑。"""
    _seed_run(env)
    assert run_slice_bounds(env.sessions.read_events(SESSION), "run-missing") is None


class _RecordingSearcher:
    """记录 query 的检索替身（形成期的 `_relevant` 与裁决期的检索都走它）。"""

    def __init__(self) -> None:
        self.queries: list[str] = []

    async def search(self, query, *, limit):
        self.queries.append(query)
        return []


@pytest.mark.asyncio
async def test_the_production_slice_grounds_formation_in_the_users_own_words(
    env: Env,
) -> None:
    """**走 `_slice`（生产切片路径）**：用户发言要在切片里拿到别名，且成为检索的 query。

    三件事同一个根因，且都静默——切片若按 `run_id` 过滤（T7a 的原形），本轮 user 消息
    被推进 `history`，于是：

    1. `current_run` 里没有用户原话（它退化成无别名的 `earlier_messages`）；
    2. 它的 `event_id` 拿不到别名 ⇒ R5 的"用户明确陈述规则"豁免与 `_is_user_fact` 的
       用户权威路径**结构上不可达**（模型没有可引的用户 ref）；
    3. `executor._run_query` 只取 `user/message` 的文本 ⇒ 拿到 `""` ⇒ `_relevant` 对空
       query 直接返回 `[]` ⇒ **R2 的"最多十条相似 active 记忆"整段为空**：模型看不到任何
       既有记忆，也就给不出 UPDATE，只能一路 ADD。

    第 ③ 条用**检索替身收到的 query** 来钉：它证明的是"检索真的被问了什么"，比断言某个
    私有函数的返回值更硬，也不必把执行器的内部函数搬进用例。
    """
    _seed_run(env)
    user_event = next(
        event for event in env.sessions.read_events(SESSION) if event.type == USER_MESSAGE
    )
    searcher = _RecordingSearcher()
    invoker = _working()
    runner = _runner(env, invoker, executor=MemoryJobExecutor(
        jobs=env.jobs, writer=env.service, searcher=searcher, invoker=invoker))

    await _notify(runner, env)
    await runner.drain()

    # ① + ②：直接问 runner 要切片（走 `_slice` 本身，不绕过它重算一遍区间）
    sealed = await env.jobs.enqueue(
        idempotency_key="probe-slice",
        session_id=SESSION, run_id=RUN)
    run_events, history = await runner._slice(sealed)
    formation = build_formation_input(run_events, history=history)
    assert user_event.event_id in set(formation.refs.values())
    assert [message.role for message in formation.current_run] == ["user", "assistant"]

    # ③：形成期的相似记忆检索问的是**用户那句话**
    assert searcher.queries, "检索根本没被调用"
    assert searcher.queries[0] == "请以后都用 pnpm 装依赖", searcher.queries[:2]


# --------------------------------------------------------------------------------------
# 3b. durable 时序与压缩后的来源（#663 P2）
# --------------------------------------------------------------------------------------


class SlowExtractionInvoker(FakeInvoker):
    """抽取调用**在飞时不返回**：把 durable 行读下来，等测试放行。

    断言的是"抽取等待期间盘上是什么"，而不是"跑完之后是什么"——后者对"先 await
    再进 FORMING"与"先进 FORMING 再 await"两种实现给出同一读数，等于没测（本票
    P2 的缺陷只在等待窗口里可见）。
    """

    def __init__(self, *, env: Env, **kwargs) -> None:
        super().__init__(**kwargs)
        self._env = env
        self.seen_stage: str | None = None
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def __call__(self, call: MemoryModelCall) -> str:
        if call.stage is MemoryModelStage.PROTECTED_FACT_EXTRACTION:
            self.seen_stage = _job_rows(self._env)[0]["stage"]
            self.entered.set()
            await self.release.wait()
        return await super().__call__(call)


def _extraction_ready(env: Env) -> None:
    _seed_run(env)
    _open_session(env).append(RUN_COMPLETED, {"status": "completed"}, run_id=RUN)


@pytest.mark.asyncio
async def test_job_is_recoverable_while_the_extractor_is_still_in_flight(env: Env) -> None:
    """慢 extractor：等待窗口内 job 必须已经在**恢复扫得到**的阶段。

    缺陷形状（本票 P2）：`run()` 先 `await` 抽取器（上限 20s，且真的发一次外部模型
    请求），之后才 `_advance(FORMING)`。那段窗口里 durable 行还是 `QUEUED`，而抽取
    请求其实已经在飞——此刻进程被杀，重启扫描认领的是一个"还没开始过"的 job。
    先持久推进到 FORMING 再 await 抽取器，窗口就关上（设计来源见 executor.py 那里）。
    """
    _extraction_ready(env)
    invoker = SlowExtractionInvoker(
        env=env, formation=[_formation_no_memory()], adjudication=[],
        constraint_extraction=['{"candidates":[]}'],
    )
    runner = _runner(env, invoker)

    await _notify(runner, env, protected_fact_token_budget=8_192)
    await asyncio.wait_for(invoker.entered.wait(), timeout=10)

    # 抽取在飞：durable 行必须已离开 QUEUED，且被恢复扫描看得到。
    assert invoker.seen_stage == MemoryJobStage.FORMING.value
    recoverable = await env.jobs.list_recoverable()
    assert [job.stage for job in recoverable] == [MemoryJobStage.FORMING]

    invoker.release.set()
    await runner.drain()
    assert _job_rows(env)[0]["stage"] == MemoryJobStage.COMPLETED.value


@pytest.mark.asyncio
async def test_main_run_does_not_wait_for_the_extractor(env: Env) -> None:
    """主 run 不等待：抽取仍被卡住时，终结通知就已经返回（AC10 的同一性质）。"""
    _extraction_ready(env)
    invoker = SlowExtractionInvoker(
        env=env, formation=[_formation_no_memory()], adjudication=[],
        constraint_extraction=['{"candidates":[]}'],
    )
    runner = _runner(env, invoker)

    job = await asyncio.wait_for(
        _notify(runner, env, protected_fact_token_budget=8_192), timeout=10,
    )
    assert job is not None
    await asyncio.wait_for(invoker.entered.wait(), timeout=10)
    assert not invoker.release.is_set()

    invoker.release.set()
    await runner.drain()


@pytest.mark.asyncio
async def test_extraction_failure_leaves_no_model_candidate_text_in_durable_state(env: Env) -> None:
    """失败不污染状态：抽取异常后 durable 行不留任何候选原文，job 仍走完终态。"""
    _extraction_ready(env)
    invoker = FakeInvoker(
        formation=[_formation_no_memory()], adjudication=[],
        constraint_extraction=[RuntimeError("provider unavailable")],
    )
    runner = _runner(env, invoker)

    await _notify(runner, env, protected_fact_token_budget=8_192)
    await runner.drain()

    row = _job_rows(env)[0]
    assert row["protected_fact_extraction_state"] == "done"
    assert row["protected_fact_extraction_candidates"] is None
    assert row["stage"] == MemoryJobStage.COMPLETED.value


def _append_compaction_bracket(session: Session, *, run_id: str, start: int, end: int) -> None:
    """写一个**持久化完整**的 4-event bracket，覆盖 `[start, end]` 的原始事件。"""
    session.append(COMPACTION_START, {"bracket_id": "b1", "source_seq_start": start,
                                      "source_seq_end": end}, run_id=run_id)
    session.append(CONTEXT_COMPACTED, {"bracket_id": "b1", "source_seq_start": start,
                                       "source_seq_end": end,
                                       "summary": "早先的对话已被压缩"}, run_id=run_id)
    session.append(COMPACTION_END, {"bracket_id": "b1"}, run_id=run_id)


@pytest.mark.asyncio
async def test_compacted_run_still_extracts_the_direct_user_constraint(env: Env) -> None:
    """压缩后的 run 仍能登记约束：来源边界是"直接用户事件"，不是"仍在最终投影里"。

    这条走完整链路（真 store / 真 JSONL / 真 runner）：压缩 → 成功终结 → 抽取 →
    登记，断的是最终 protected fact 本身。
    """
    value = "请以后都用 pnpm 装依赖"
    _seed_run(env, user_text=value)
    session = _open_session(env)
    events = session.events
    source = events[env.marks[(SESSION, RUN)]]
    # 压缩掉本轮之前的整段（含本轮用户消息），再写成功终结。
    _append_compaction_bracket(session, run_id=RUN, start=events[0].seq, end=source.seq)
    session.append(RUN_COMPLETED, {"status": "completed"}, run_id=RUN)

    # 前提：投影里已经没有原文了（只有 summary）——否则这条用例没测到 P2。
    projected = [
        message for message, _range in derive_messages_with_source_ranges(session.events)
    ]
    assert not any(
        isinstance(message, HumanMessage) and value in (message.content or "")
        for message in projected
    )

    invoker = _working(constraint_extraction=[json.dumps({
        "candidates": [{"source": "u0", "value": value}],
    }, ensure_ascii=False)])
    runner = _runner(env, invoker)

    await _notify(runner, env, protected_fact_token_budget=8_192)
    await runner.drain()

    facts = [fact for fact in derive_protected_facts(env.sessions.read_events(SESSION))
             if fact.type == "constraint"]
    assert [(fact.value, fact.source_event_id, fact.status) for fact in facts] == [
        (value, source.event_id, "active"),
    ]
    # 压缩段落本身（assistant / summary）没有被当成来源：别名只发给了用户原文。
    extraction = next(call for call in invoker.calls
                      if call.stage is MemoryModelStage.PROTECTED_FACT_EXTRACTION)
    assert extraction.payload == {"messages": [{"source": "u0", "content": value}]}


@pytest.mark.asyncio
async def test_assistant_text_never_becomes_a_constraint_source(env: Env) -> None:
    """assistant 文本不是来源（与压缩无关的既有边界，和上一条同侧钉住）。"""
    value = "请以后都用 pnpm 装依赖"
    _seed_run(env, user_text=value)
    session = _open_session(env)
    session.append(MODEL_COMPLETED, {"content": "以后都用 npm 装依赖"}, run_id=RUN)
    session.append(RUN_COMPLETED, {"status": "completed"}, run_id=RUN)
    invoker = _working(constraint_extraction=[json.dumps({
        "candidates": [{"source": "u0", "value": "以后都用 npm 装依赖"}],
    }, ensure_ascii=False)])
    runner = _runner(env, invoker)

    await _notify(runner, env, protected_fact_token_budget=8_192)
    await runner.drain()

    facts = [fact for fact in derive_protected_facts(env.sessions.read_events(SESSION))
             if fact.type == "constraint"]
    assert facts == []
    extraction = next(call for call in invoker.calls
                      if call.stage is MemoryModelStage.PROTECTED_FACT_EXTRACTION)
    assert [message["content"] for message in extraction.payload["messages"]] == [value]


@pytest.mark.asyncio
async def test_earlier_run_user_message_is_not_a_source_for_this_run(env: Env) -> None:
    """跨 run 负例（AC24）：来源必须落在**本 job 的可信 run slice** 里。

    早先那一轮的原文虽然也是直接用户消息，但它不属于本次成功 run 的切片——抽取只
    处理完成事件对应的这一段，不回头扫描整段 history。
    """
    _seed_run(env, run_id="run-0", user_text="早先那一轮的原文")
    _seed_run(env, run_id=RUN, user_text="请以后都用 pnpm 装依赖")
    session = _open_session(env)
    session.append(RUN_COMPLETED, {"status": "completed"}, run_id=RUN)

    invoker = _working(constraint_extraction=[json.dumps({
        "candidates": [{"source": "u0", "value": "早先那一轮的原文"}],
    }, ensure_ascii=False)])
    runner = _runner(env, invoker)

    await _notify(runner, env, protected_fact_token_budget=8_192)
    await runner.drain()

    extraction = next(call for call in invoker.calls
                      if call.stage is MemoryModelStage.PROTECTED_FACT_EXTRACTION)
    assert [message["content"] for message in extraction.payload["messages"]] == [
        "请以后都用 pnpm 装依赖",
    ]
    facts = [fact for fact in derive_protected_facts(env.sessions.read_events(SESSION))
             if fact.type == "constraint"]
    assert facts == []
