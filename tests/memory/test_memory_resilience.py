"""BUG-014 记忆链路弹性：embedding SDK 重试、检索超时可配置、抽取退避重试。

三态覆盖：
- 瞬时错误（超时/5xx）→ 重试 1 次后成功，无降级；
- 瞬时错误两次都失败 → 降级且原因带 `after_1_retry`；
- 4xx 语义（认证/参数错）→ **不重试**直接降级。

#1719：V1 整合器（`memory/consolidation.py`）与其写回预算随 #1491 退役；
本文件覆盖的抽取器模块**仍被生产复用**——`_is_runtime_injected` 由
`memory/v2/eligibility.py`、`projection.py`、`policy.py` 调用，`_clip_events`
由 `skills/promote.py` 调用；而 `MemoryExtractor.extract` 的抽取重试路径
目前**仅由本文件的测试钉住**，无生产调用方。检索超时配置仍由
`capability/wiring.py` 读取以构造 V2 provider。
"""

from __future__ import annotations

import pytest
from langchain_core.messages import AIMessage

from agent_harness.config import Settings
from agent_harness.memory.embeddings import create_embeddings
from agent_harness.memory.extractor import MemoryExtractor, _is_retryable
from agent_harness.memory.types import MemoryScope
from agent_harness.memory.v2.recall import MemoryV2ContextProvider
from agent_harness.session import SessionEvent


def user(content):
    return SessionEvent(seq=0, type="user/message", session_id="s", data={"content": content})


class _Flaky:
    """第一次抛 error、第二次成功的模型替身；记录调用次数。"""

    def __init__(self, error: Exception) -> None:
        self._error = error
        self.calls = 0

    async def ainvoke(self, messages):
        self.calls += 1
        if self.calls == 1:
            raise self._error
        return AIMessage(content='[{"scope":"user","content":"Prefers Rust","importance":0.6}]')


class _AlwaysFails:
    def __init__(self, error: Exception) -> None:
        self._error = error
        self.calls = 0

    async def ainvoke(self, messages):
        self.calls += 1
        raise self._error


# ── 配置与装配（检索侧）──


def test_settings_memory_search_timeout_default_10s():
    settings = Settings(_env_file=None)
    assert settings.memory_search_timeout_seconds == 10.0


def test_settings_memory_search_timeout_injectable():
    settings = Settings(_env_file=None, memory_search_timeout_seconds=3.5)
    assert settings.memory_search_timeout_seconds == 3.5


def test_provider_default_timeout_is_10s():
    """`capability/wiring.py` 不传 timeout 时，V2 provider 的默认检索超时是 10s。"""
    provider = MemoryV2ContextProvider(None)
    assert provider._timeout == 10.0


def test_embeddings_max_retries_is_2(monkeypatch):
    """SDK 层 max_retries 0→2：捕获构造参数断言（不真连网）。"""
    captured: dict = {}

    class _FakeEmbeddings:
        def __init__(self, **kwargs):
            captured.update(kwargs)

    monkeypatch.setattr("agent_harness.memory.embeddings.OpenAIEmbeddings", _FakeEmbeddings)
    settings = Settings(_env_file=None, embedding_model="m", embedding_base_url="u",
                        embedding_api_key="k", embedding_dimensions=8)
    create_embeddings(settings)
    assert captured["max_retries"] == 2
    assert captured["request_timeout"] == 15


# ── 重试判定：4xx 不重试 ──


class _WithStatus(Exception):
    def __init__(self, status: int | None) -> None:
        self.status_code = status


def test_retryable_timeout_error():
    # 超时是上游 ainvoke 超时（外层 asyncio.timeout 抛出）——上游挂起是瞬时的，值得重试。
    assert _is_retryable(TimeoutError())


def test_retryable_server_error():
    assert _is_retryable(_WithStatus(500))


def test_not_retryable_auth_error():
    assert not _is_retryable(_WithStatus(401))


def test_not_retryable_bad_request():
    assert not _is_retryable(_WithStatus(422))


def test_unknown_error_treated_as_retryable():
    """判定不了（无状态信息）按瞬时处理——宁可多试一次，不多掉一级。"""
    assert _is_retryable(RuntimeError("weird"))


def test_parse_error_not_retryable():
    """解析类错误（同一响应重试结果必然相同）不重试。"""
    assert not _is_retryable(ValueError("bad json"))
    from pydantic import ValidationError
    try:
        from pydantic import TypeAdapter
        TypeAdapter(list[int]).validate_python(["x"])
    except ValidationError as error:
        assert not _is_retryable(error)


def test_cause_chain_4xx_not_retryable():
    inner = _WithStatus(403)
    outer = RuntimeError("wrapped")
    outer.__cause__ = inner
    assert not _is_retryable(outer)


# ── 抽取：退避重试 1 次 ──


@pytest.mark.asyncio
async def test_extractor_transient_error_retried_then_success(monkeypatch):
    import agent_harness.memory.extractor as extractor_mod
    monkeypatch.setattr(extractor_mod, "_RETRY_BACKOFF_SECONDS", 0)
    model = _Flaky(TimeoutError())
    outcome = await MemoryExtractor(model).extract([user("hi")])
    assert model.calls == 2
    assert outcome.degraded_reason is None
    assert outcome.candidates == [(MemoryScope.USER, "Prefers Rust", {"importance": 0.6})]


@pytest.mark.asyncio
async def test_extractor_transient_error_retry_exhausted_degrades_with_marker(monkeypatch):
    import agent_harness.memory.extractor as extractor_mod
    monkeypatch.setattr(extractor_mod, "_RETRY_BACKOFF_SECONDS", 0)
    model = _AlwaysFails(TimeoutError())
    outcome = await MemoryExtractor(model).extract([user("hi")])
    assert model.calls == 2  # 恰好重试 1 次
    assert outcome.degraded_reason == "heuristic_fallback: TimeoutError(after_1_retry)"


@pytest.mark.asyncio
async def test_extractor_4xx_not_retried(monkeypatch):
    import agent_harness.memory.extractor as extractor_mod
    monkeypatch.setattr(extractor_mod, "_RETRY_BACKOFF_SECONDS", 0)

    class _Auth(Exception):
        status_code = 401

    model = _AlwaysFails(_Auth())
    outcome = await MemoryExtractor(model).extract([user("hi")])
    assert model.calls == 1  # 不重试
    assert "after_1_retry" not in (outcome.degraded_reason or "")
