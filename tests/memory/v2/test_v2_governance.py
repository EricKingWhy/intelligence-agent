"""MEM-V2-4: deletion, settings, source authority, and explicit command contracts."""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio

from agent_harness.capability.wiring import _MemorySettingsContextProvider
from agent_harness.identity import (
    IdentityContext,
    identity_context_var,
    set_identity_context,
)
from agent_harness.memory.types import memory_session_var
from agent_harness.memory.v2._sqlite import connect
from agent_harness.memory.v2.capability import MemoryIndexDeletePending, MemoryV2Service
from agent_harness.memory.v2.commands import (
    explicit_forget_query_matches,
    explicit_remember_matches,
    has_forget_intent,
)
from agent_harness.memory.v2.index import InMemoryMemoryV2Index, MemoryV2IndexRelay
from agent_harness.memory.v2.store import SqliteMemoryV2Store
from agent_harness.memory.v2.tools import (
    ForgetMemoryV2Tool,
    RememberMemoryV2Tool,
    _ForgetV2Args,
    _RememberV2Args,
)
from agent_harness.memory.v2.types import (
    EpisodicPayload,
    MemoryKind,
    MemoryStatus,
    MemoryTier,
    ProceduralPayload,
    SemanticCategory,
    SemanticPayload,
    SourceType,
)
from agent_harness.session import (
    RUN_STARTED,
    USER_MESSAGE,
    JsonlSessionStore,
    Session,
    SessionEvent,
    run_context_var,
)
from agent_harness.session.event import MEMORY_DEGRADED
from tests.memory.v2._records import make_draft

IDENTITY = IdentityContext("tenant-a", "user-a", ["user"])


@pytest_asyncio.fixture
async def governance(tmp_path):
    store = SqliteMemoryV2Store(tmp_path / "memory-v2.db")
    await store.initialize()
    index = InMemoryMemoryV2Index()
    relay = MemoryV2IndexRelay(store, index)
    return MemoryV2Service(store, index, relay=relay), store, index


async def _write_user_turn(sessions: JsonlSessionStore, session_id: str, text: str) -> str:
    user_event = SessionEvent(
        seq=0, type=USER_MESSAGE, session_id=session_id, data={"content": text},
    )
    start_event = SessionEvent(
        seq=1, type=RUN_STARTED, session_id=session_id, run_id="run-1", data={},
    )
    sessions.append_event(session_id, user_event)
    sessions.append_event(session_id, start_event)
    return user_event.event_id


def _semantic_payload(fact: str) -> SemanticPayload:
    return SemanticPayload(
        subject=fact, fact=fact, category=SemanticCategory.PREFERENCE,
    )


@pytest.mark.asyncio
async def test_delete_erases_all_versions_and_keeps_only_content_free_tombstones(governance):
    service, store, index = governance
    first = await service.create(make_draft(content="最初的偏好"))
    second = await service.update(first.id, make_draft(content="修订后的偏好"))
    await MemoryV2IndexRelay(store, index).flush()

    receipt = await service.delete(second.id)

    assert receipt.deleted and {item.memory_id for item in receipt.memories} == {first.id, second.id}
    for memory_id in (first.id, second.id):
        with pytest.raises(KeyError):
            await store.get(memory_id)
    assert await index.search("偏好", 10) == []
    pending = await store.pending()
    assert {item.operation.value for item in pending} == {"delete"}
    assert all(item.record is None for item in pending)

    # #1494 / ADR-0058 D7：墓碑是 memory-state/tombstones/<memory_id>.json。
    rows = []
    for path in store.state_root.tombstones_dir.glob("*.json"):
        rows.append(json.loads(path.read_text(encoding="utf-8")))
    rows.sort(key=lambda row: row["version"], reverse=True)
    assert {key for key in rows[0]} == {
        "schema", "memory_id", "root_id", "version", "deleted_at", "expires_at",
        "deletion_reason", "content_hashes", "source_hashes",
    }
    serialized = json.dumps(rows, ensure_ascii=False)
    assert "最初的偏好" not in serialized and "修订后的偏好" not in serialized
    assert "hash-1" not in serialized and "event-1" not in serialized
    assert [(row["memory_id"], row["version"]) for row in rows] == [
        (second.id, 2), (first.id, 1),
    ]


@pytest.mark.asyncio
async def test_legacy_routing_tombstones_are_imported_into_the_file_owner(tmp_path):
    """#1495：旧库的 `memory_v2_tombstones`（带三元键）不再原地加列。

    从 #1494 起墓碑由文件 owner（`memory-state/tombstones/`）承载，旧表只经一次性
    导入搬过去。判别性：导入后文件里既有墓碑、又**没有**任何路由列。
    """
    database_path = tmp_path / "legacy-memory-v2.db"
    async with connect(database_path) as connection:
        await connection.execute(
            "CREATE TABLE memory_v2_tombstones ("
            "memory_id TEXT PRIMARY KEY, root_id TEXT NOT NULL, tenant_id TEXT NOT NULL, "
            "user_id TEXT NOT NULL, scope TEXT NOT NULL, project_id TEXT, deleted_at TEXT NOT NULL, "
            "expires_at TEXT NOT NULL, deletion_reason TEXT NOT NULL, content_hashes TEXT NOT NULL, "
            "source_hashes TEXT NOT NULL)"
        )
        await connection.execute(
            "INSERT INTO memory_v2_tombstones VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("old-memory", "old-root", "tenant-a", "user-a", "user_global", None,
             "2026-09-25T00:00:00+00:00", "2099-10-25T00:00:00+00:00",
             "user_request", "[]", "[]"),
        )
        await connection.commit()

    from agent_harness.memory.v2.commit import build_markdown_commit
    from agent_harness.memory.v2.legacy_import import import_legacy_state
    from agent_harness.memory.v2.markdown_store import MarkdownMemoryStore

    store = SqliteMemoryV2Store(database_path)
    await store.initialize()
    commit = build_markdown_commit(MarkdownMemoryStore(tmp_path / "memories"), tmp_path)
    imported = await import_legacy_state(store, commit)

    assert imported["tombstones"] == 1
    files = list(store.state_root.tombstones_dir.glob("*.json"))
    assert len(files) == 1
    payload = json.loads(files[0].read_text(encoding="utf-8"))
    # AC3：档案仍要能解释来源——旧三元键**留在档案里**当出处标签，只是不再参与路由。
    assert (payload["tenant_id"], payload["user_id"], payload["scope"]) ==         ("tenant-a", "user-a", "user_global")
    assert payload["project_id"] is None
    assert payload["memory_id"] == "old-memory"


@pytest.mark.asyncio
async def test_index_delete_failure_keeps_durable_delete_and_stale_hits_unreadable(governance):
    service, store, index = governance
    record = await service.create(make_draft(content="index delete retry"))
    await service._relay.flush()
    index.fail_delete = RuntimeError("injected index failure")

    with pytest.raises(MemoryIndexDeletePending) as pending:
        await service.delete(record.id)
    assert pending.value.memory_ids == (record.id,)
    with pytest.raises(KeyError):
        await store.get(record.id)
    assert [change.operation.value for change in await store.pending()] == ["delete"]
    assert await service.search(
        "index delete", limit=10,
    ) == []

    index.fail_delete = None
    await service._relay.flush()
    assert await store.pending() == []
    assert await index.search("index delete", 10) == []


@pytest.mark.asyncio
async def test_deleted_automatic_sources_cannot_replay_but_new_explicit_command_can(governance):
    service, store, _index = governance
    deleted = await service.create(make_draft(content="用户偏好简洁直接的回答"))
    await service.delete(deleted.id)

    with pytest.raises(ValueError, match="matches a deleted source"):
        await service.create(make_draft(content="用户偏好简洁直接地回答"))

    explicit = await service.create(make_draft(
        content=deleted.content, source_type=SourceType.EXPLICIT_COMMAND,
        source_event_ids=["new-explicit-event"],
    ))
    assert explicit.source_type is SourceType.EXPLICIT_COMMAND
    assert (await store.get(explicit.id)).content == deleted.content


@pytest.mark.asyncio
async def test_bulk_delete_is_atomic_and_covers_invalidated_records(governance, monkeypatch):
    service, store, _index = governance
    active = await service.create(make_draft(content="active root"))
    invalidated = await service.create(make_draft(
        content="invalidated root", source_event_ids=["event-invalidated"],
    ))
    await service.invalidate(invalidated.id)

    original_enqueue = store._enqueue
    calls = 0

    async def fail_second_enqueue(*args):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("injected transaction failure")
        await original_enqueue(*args)

    monkeypatch.setattr(store, "_enqueue", fail_second_enqueue)
    with pytest.raises(RuntimeError, match="injected transaction failure"):
        await store.bulk_delete(kind=None)
    monkeypatch.setattr(store, "_enqueue", original_enqueue)

    # 记录层是原子的：一次失败的批量删除不得留下半删的 records。
    assert (await store.get(active.id)).status is MemoryStatus.ACTIVE
    assert (await store.get(invalidated.id)).status is MemoryStatus.INVALIDATED
    # 墓碑文件是**先于内容**写的（ADR-0058 D7），跨载体不原子——这里刻意不断言它为空；
    # 收敛靠重入：存储层的重试必须能把两个 root 都删干净（含已失效的那个）。
    receipts = await store.bulk_delete(kind=None)
    assert len(receipts) == 2 and all(receipt.deleted for receipt in receipts)
    assert sum(len(receipt.memories) for receipt in receipts) == 2
    for memory_id in (active.id, invalidated.id):
        with pytest.raises(KeyError):
            await store.get(memory_id)


@pytest.mark.asyncio
async def test_tombstone_replay_window_and_independent_settings_survive_restart(tmp_path):
    now = [datetime(2026, 9, 25, tzinfo=UTC)]
    store = SqliteMemoryV2Store(tmp_path / "memory-v2.db", clock=lambda: now[0])
    await store.initialize()
    record = await store.create(make_draft(content="保留三十天的删除哈希"))
    await store.delete(record.id)
    await store.update_settings(extraction_enabled=False)
    await store.update_settings(recall_enabled=False)

    reopened = SqliteMemoryV2Store(tmp_path / "memory-v2.db", clock=lambda: now[0])
    await reopened.initialize()
    settings = await reopened.get_settings()
    assert settings.extraction_enabled is False and settings.recall_enabled is False
    # ADR-0058 D6 / 裁决 7：本机设置没有身份路由——同一台机器上的另一个身份读到
    # 同一份开关，而不是各自一份默认值。
    assert await reopened.get_settings() == settings
    now[0] += timedelta(days=30)
    assert await reopened.purge_expired_tombstones() == 1
    with pytest.raises(KeyError):
        await reopened.delete(record.id)


@pytest.mark.asyncio
async def test_fallback_enabled_defaults_on_and_round_trips(tmp_path):
    """#1039：降级开关默认**开**（PRD §5.3 第 4 条修订），且与另两个开关相互独立。"""
    store = SqliteMemoryV2Store(tmp_path / "memory-v2.db")
    await store.initialize()

    assert (await store.get_settings()).fallback_enabled is True

    await store.update_settings(fallback_enabled=False)
    settings = await store.get_settings()
    assert settings.fallback_enabled is False
    # 改一个开关不牵动另两个（per-field patching 的既有语义）。
    assert settings.extraction_enabled is True
    assert settings.recall_enabled is True


@pytest.mark.asyncio
async def test_legacy_identity_keyed_settings_are_imported_with_the_fallback_default(tmp_path):
    """#1495：旧库 `memory_v2_settings`（主键是 tenant+user）不再原地加列。

    从 #1494 起设置由文件 owner（`memory-state/settings.json`）承载，旧行经一次性导入；
    旧行从未表达过 `fallback_enabled`，导入后落在裁决默认「开」。
    """
    database_path = tmp_path / "legacy-memory-v2.db"
    async with connect(database_path) as connection:
        await connection.execute(
            "CREATE TABLE memory_v2_settings ("
            "tenant_id TEXT NOT NULL, user_id TEXT NOT NULL, "
            "extraction_enabled INTEGER NOT NULL, recall_enabled INTEGER NOT NULL, "
            "updated_at TEXT NOT NULL, PRIMARY KEY (tenant_id, user_id))"
        )
        await connection.execute(
            "INSERT INTO memory_v2_settings VALUES (?, ?, ?, ?, ?)",
            ("tenant-a", "user-a", 0, 1, "2026-09-25T00:00:00+00:00"),
        )
        await connection.commit()

    from agent_harness.memory.v2.commit import build_markdown_commit
    from agent_harness.memory.v2.legacy_import import import_legacy_state
    from agent_harness.memory.v2.markdown_store import MarkdownMemoryStore

    store = SqliteMemoryV2Store(database_path)
    await store.initialize()
    commit = build_markdown_commit(MarkdownMemoryStore(tmp_path / "memories"), tmp_path)
    imported = await import_legacy_state(store, commit)
    assert imported["settings"] == 1

    settings = await store.get_settings()
    assert settings.fallback_enabled is True
    # 迁移不丢失既有列的值。
    assert settings.extraction_enabled is False
    assert settings.recall_enabled is True


@pytest.mark.asyncio
async def test_durable_recall_setting_gates_the_existing_context_provider(governance):
    service, _store, _index = governance

    class _Provider:
        def __init__(self):
            self.calls = 0

        async def select(self, session, token_budget):
            self.calls += 1
            return ["recalled context"]

    provider = _Provider()
    guarded = _MemorySettingsContextProvider(provider, service)
    identity_token = set_identity_context(IDENTITY)
    try:
        assert await guarded.select(object(), 100) == ["recalled context"]
        await service.update_settings(recall_enabled=False)
        assert await guarded.select(object(), 100) == []
        assert provider.calls == 1
        await service.update_settings(recall_enabled=True)
        assert await guarded.select(object(), 100) == ["recalled context"]
        assert provider.calls == 2
    finally:
        identity_context_var.reset(identity_token)


@pytest.mark.asyncio
async def test_recall_settings_failure_is_a_single_redacted_degradation(tmp_path):
    class _BrokenService:
        async def get_settings(self, _identity):
            raise RuntimeError("secret settings backend detail")

    class _Provider:
        async def select(self, *_args):
            raise AssertionError("recall must not run when its setting is unavailable")

    session = Session.start(
        JsonlSessionStore(root=tmp_path / "sessions"), session_id="session-settings-failed",
    )
    guarded = _MemorySettingsContextProvider(_Provider(), _BrokenService())
    identity_token = set_identity_context(IDENTITY)
    run_token = run_context_var.set("run-settings-failed")
    try:
        assert await guarded.select(session, 100) == []
    finally:
        run_context_var.reset(run_token)
        identity_context_var.reset(identity_token)

    degraded = [event for event in session.events if event.type == MEMORY_DEGRADED]
    assert len(degraded) == 1
    assert degraded[0].run_id == "run-settings-failed"
    assert degraded[0].data == {
        "operation": "recall", "stage": "retrieval",
        "reason_code": "retrieval_unavailable", "job_id": None,
        "attempts": 1, "fallback_used": False,
    }
    assert "secret settings backend detail" not in str(degraded[0].data)


@pytest.mark.asyncio
async def test_automatic_evidence_cannot_supersede_or_invalidate_user_edit(governance):
    service, store, _index = governance
    first = await service.create(make_draft(content="原始事实"))
    edited = await service.edit(
        first.id, expected_version=1, content="用户权威修订",
        payload=_semantic_payload("用户权威修订"),
    )
    assert edited.version == 2 and edited.source_type is SourceType.USER_EDIT

    with pytest.raises(PermissionError, match="cannot supersede"):
        await store.update(edited.id, make_draft(content="助手反驳"))
    with pytest.raises(PermissionError, match="cannot be invalidated"):
        await service.invalidate(edited.id)
    assert (await store.get(edited.id)).status is MemoryStatus.ACTIVE


@pytest.mark.asyncio
async def test_edit_cannot_resurrect_a_memory_deleted_after_its_initial_read(
    governance, monkeypatch,
):
    service, store, _index = governance
    original = await service.create(make_draft(content="需要删除的权威事实"))
    insert_started = asyncio.Event()
    resume_insert = asyncio.Event()
    insert = store._insert

    async def pause_before_insert(*args, **kwargs):
        insert_started.set()
        await resume_insert.wait()
        return await insert(*args, **kwargs)

    monkeypatch.setattr(store, "_insert", pause_before_insert)
    edit_task = asyncio.create_task(store.update(
        original.id,
        make_draft(content="删除后不应复活", source_type=SourceType.USER_EDIT),
    ))
    await asyncio.wait_for(insert_started.wait(), timeout=1)
    try:
        receipt = await service.delete(original.id)
        assert receipt.deleted
    finally:
        resume_insert.set()

    with pytest.raises(ValueError, match="changed|no longer active"):
        await edit_task
    assert await store.list_records() == []


@pytest.mark.asyncio
async def test_invalidate_cannot_overwrite_a_version_superseded_after_its_initial_read(
    governance, monkeypatch,
):
    service, store, _index = governance
    original = await service.create(make_draft(content="等待失效的事实"))
    read_complete = asyncio.Event()
    resume_invalidation = asyncio.Event()
    authorized_row = store._authorized_row
    first_read = True

    async def pause_after_first_read(*args, **kwargs):
        nonlocal first_read
        row = await authorized_row(*args, **kwargs)
        if first_read:
            first_read = False
            read_complete.set()
            await resume_invalidation.wait()
        return row

    monkeypatch.setattr(store, "_authorized_row", pause_after_first_read)
    invalidate_task = asyncio.create_task(service.invalidate(original.id))
    await asyncio.wait_for(read_complete.wait(), timeout=1)
    updated = await store.update(
        original.id, make_draft(content="更新后的事实"),
    )
    resume_invalidation.set()

    with pytest.raises(ValueError, match="changed|no longer active"):
        await invalidate_task
    assert (await store.get(original.id)).status is MemoryStatus.SUPERSEDED
    assert (await store.get(updated.id)).status is MemoryStatus.ACTIVE


def test_explicit_command_match_rejects_negated_intent():
    assert explicit_remember_matches("Please remember I prefer tea", "I prefer tea")
    assert explicit_remember_matches("Can you remember that I prefer tea?", "I prefer tea")
    assert not explicit_remember_matches(
        "Can you remember if I prefer tea?", "I prefer tea",
    )
    assert not explicit_remember_matches(
        "Could you remember whether I prefer tea?", "I prefer tea",
    )
    assert explicit_remember_matches(
        "Remember I prefer tea even if coffee is unavailable", "I prefer tea",
    )
    assert explicit_remember_matches(
        "请记住我常用的问候语是“你好吗”", "我常用的问候语是“你好吗”",
    )
    assert explicit_remember_matches(
        "请记住我常用的问候语是你好吗", "我常用的问候语是你好吗",
    )
    assert not explicit_remember_matches("请记住我喜欢茶吗", "我喜欢茶吗")
    assert explicit_remember_matches(
        "Remember my office uses Slack. I don't agree with my manager's explanation.",
        "my office uses Slack",
    )
    assert not explicit_remember_matches(
        "请你记得我是否患有抑郁症", "患有抑郁症",
    )
    assert not explicit_remember_matches("Do not remember this chat", "this chat")
    assert not explicit_remember_matches(
        "You should not remember this: I prefer tea", "I prefer tea",
    )
    assert not explicit_remember_matches(
        "Remember I prefer tea. My diagnosis is X.", "My diagnosis is X",
    )
    assert not explicit_remember_matches("I remember I prefer tea", "I prefer tea")
    assert not explicit_remember_matches("I’ll remember I prefer tea", "I prefer tea")
    assert not explicit_remember_matches("我记得我喜欢喝茶", "我喜欢喝茶")
    assert not explicit_remember_matches("我记住了我喜欢喝茶", "我喜欢喝茶")
    assert not explicit_remember_matches(
        "You shouldn’t remember this: I prefer tea", "I prefer tea",
    )
    assert not explicit_remember_matches(
        "Remember I prefer tea, but do not store my diagnosis: I have lupus",
        "I have lupus",
    )
    assert not explicit_remember_matches(
        "Remember tea and avoid storing my diagnosis: I have lupus.", "I have lupus",
    )
    assert not explicit_remember_matches(
        "Remember I like tea and don't include my diagnosis in memory: I have lupus",
        "I have lupus",
    )
    assert not explicit_remember_matches(
        "Remember my tea preference and not to include my diagnosis in memory: I have lupus",
        "I have lupus",
    )
    assert not explicit_remember_matches(
        "Remember my tea preference and avoid including my diagnosis in memory: I have lupus",
        "I have lupus",
    )
    assert not explicit_remember_matches(
        "Remember tea and exclude my diagnosis from memory: I have lupus", "I have lupus",
    )
    assert not explicit_remember_matches(
        "Remember tea and omit my diagnosis from memory: I have lupus", "I have lupus",
    )
    assert not explicit_remember_matches(
        "Remember tea and I don't want to include my diagnosis in memory: I have lupus",
        "I have lupus",
    )
    assert not explicit_remember_matches(
        "Remember tea and no need to add my diagnosis to memory: I have lupus", "I have lupus",
    )
    assert not explicit_remember_matches(
        "Remember tea and I don't want you storing my diagnosis in memory: I have lupus",
        "I have lupus",
    )
    assert not explicit_remember_matches(
        "Remember tea and I don't want my diagnosis stored in memory: I have lupus",
        "I have lupus",
    )
    assert not explicit_remember_matches(
        "Remember tea and I don't want the system to include my diagnosis in memory: I have lupus",
        "I have lupus",
    )
    assert not explicit_remember_matches(
        "Remember tea and keep my diagnosis out of memory: I have lupus", "I have lupus",
    )
    assert not explicit_remember_matches(
        "Remember tea and I do not consent to storing my diagnosis in memory: I have lupus",
        "I have lupus",
    )
    for text, candidate in (
        ("Remember my diagnosis is lupus, but keep my diagnosis out of memory", "my diagnosis is lupus"),
        ("Remember my diagnosis is lupus; I do not consent to storing it in memory", "my diagnosis is lupus"),
        ("Remember my diagnosis is lupus. I do not consent to storing it in memory", "my diagnosis is lupus"),
        ("Remember I have lupus. I don't want this remembered.", "I have lupus"),
        ("Remember I have lupus. I don't want this memorized.", "I have lupus"),
        ("Remember I have lupus. Do not memorize this.", "I have lupus"),
        ("Remember tea. I'd rather you not remember this.", "tea"),
        ("Remember tea. I don't wish to have this remembered.", "tea"),
        ("Remember tea. I wish you wouldn't remember this.", "tea"),
        ("Remember tea. Please avoid remembering this.", "tea"),
        ("Remember tea. I do not agree to this.", "tea"),
        ("Remember I have lupus. I don't want this in long-term memory.", "I have lupus"),
        ("Remember I have lupus. I would prefer this not to be remembered.", "I have lupus"),
        ("Remember I have lupus. I would prefer not to have this remembered.", "I have lupus"),
        ("Remember I have lupus. I don't want you remembering this.", "I have lupus"),
        ("Remember tea and I opt out of storing my diagnosis in memory: I have lupus", "I have lupus"),
        ("Remember tea and I am opting out of storing my diagnosis in memory: I have lupus", "I have lupus"),
        ("Remember tea and I withdraw consent to storing my diagnosis in memory: I have lupus", "I have lupus"),
        ("Remember tea, there is no consent to storing my diagnosis in memory: I have lupus", "I have lupus"),
        ("Remember tea and I do not give consent to storing my diagnosis in memory: I have lupus", "I have lupus"),
        ("Remember tea and I refuse to consent to storing my diagnosis in memory: I have lupus", "I have lupus"),
        ("Remember tea and I refuse consent to storing my diagnosis in memory: I have lupus", "I have lupus"),
        ("Remember tea, but I am opting out of this.", "tea"),
        ("Remember tea; I am opting out of that.", "tea"),
        ("Remember tea. I do not consent.", "tea"),
        ("Remember tea. I refuse consent.", "tea"),
        ("Remember tea. I do not give consent.", "tea"),
        ("Remember tea and I do not agree to store my diagnosis in memory: I have lupus", "I have lupus"),
        ("Remember tea and I do not authorize storing my diagnosis in memory: I have lupus", "I have lupus"),
        ("记住茶，我不同意把病情写入记忆：我患有抑郁症", "我患有抑郁症"),
        ("记住茶，我不同意。", "茶"),
        ("记住茶，我拒绝同意。", "茶"),
        ("记住茶，我不愿意让你记住病情。", "茶"),
    ):
        assert not explicit_remember_matches(text, candidate)
        assert not explicit_remember_matches(text, "tea")
    assert not explicit_remember_matches(
        "Remember I prefer tea, and keep my diagnosis out of memory: I have lupus",
        "I prefer tea",
    )
    assert not explicit_remember_matches(
        "Remember I prefer tea, and I do not consent to storing my diagnosis in memory: I have lupus",
        "I prefer tea",
    )
    assert not explicit_remember_matches(
        "Remember tea and keep my diagnosis out of memory: I have lupus", "tea",
    )
    assert explicit_remember_matches(
        "Remember I prefer tea, and do you remember whether I prefer coffee?", "I prefer tea",
    )
    assert not explicit_remember_matches(
        "Remember I prefer tea and remember whether I prefer coffee", "I prefer coffee",
    )
    assert explicit_remember_matches(
        "Remember I prefer tea and remember whether I prefer coffee", "I prefer tea",
    )
    assert not explicit_remember_matches(
        "Remember I prefer tea and remember whether I prefer coffee",
        "I prefer tea and remember whether I prefer coffee",
    )
    assert not explicit_remember_matches(
        "记住我喜欢茶并且你记得我是否喜欢咖啡吗", "我喜欢咖啡",
    )
    assert explicit_remember_matches(
        "记住我喜欢茶并且你记得我是否喜欢咖啡吗", "我喜欢茶",
    )
    assert not explicit_remember_matches(
        "Remember not to store my diagnosis, and remember I prefer tea", "I prefer tea",
    )
    assert not explicit_remember_matches(
        "记住我喜欢茶而且不要把病情写入记忆：我患有抑郁症", "我患有抑郁症",
    )
    assert not explicit_remember_matches(
        "记住我喜欢茶而且我不想把病情写入记忆：我患有抑郁症", "我患有抑郁症",
    )
    assert not explicit_remember_matches(
        "记住我喜欢茶而且不希望把病情加入记忆：我患有抑郁症", "我患有抑郁症",
    )
    assert not explicit_remember_matches(
        "记得我患有抑郁症吗？", "我患有抑郁症",
    )
    assert not explicit_remember_matches("不要记住这次对话", "这次对话")
    assert has_forget_intent("Forget preferred editor")
    assert not has_forget_intent("Don't forget my preferred editor")
    assert not has_forget_intent("You shouldn't forget my preferred editor")
    assert not has_forget_intent(
        "PLEASE FORGET MY PREFERRED EDITOR, BUT DO NOT DELETE THE MEMORY ABOUT MY PREFERRED EDITOR."
    )
    assert not has_forget_intent("Don't delete the memory about coffee")
    assert not has_forget_intent("Don’t delete the memory about coffee")
    assert not has_forget_intent("I don't want you to delete the memory about coffee")
    assert not has_forget_intent("我不想让你删除记忆：咖啡偏好")
    assert not explicit_forget_query_matches(
        "I’ll forget the memory about coffee", "coffee",
    )
    assert not explicit_forget_query_matches(
        "我忘记了这条关于咖啡的记忆", "咖啡",
    )
    assert not explicit_forget_query_matches(
        "Forget my coffee preference. I also like tea.", "tea",
    )
    assert explicit_forget_query_matches("Forget my coffee preference", "coffee")
    assert not has_forget_intent("不要忘记我的编辑器偏好")


def test_remember_args_accept_payload_text_outside_consented_content():
    """#1440 F-05 推翻披露：`payload ⊆ content` 逐字校验已按 #1353 §0 裁决 3 移除。

    原用例（`test_remember_args_reject_payload_text_outside_consented_content`）钉住
    `_payload_text_is_covered_by_content` 的硬闸；裁决 3 明定垫片「放弃 verbatim 校验，
    折中为 add 的软校验」。软校验在执行期比对**本轮 user message**（见
    `test_1440_shim_drift.py::test_remember_tool_uses_soft_check_*`），参数面不再
    对 payload 做逐字包含检查。
    """
    for subject, fact in (("I", "I have lupus"), ("I have lupus", "I prefer tea")):
        args = _RememberV2Args(
            content="I prefer tea", kind=MemoryKind.SEMANTIC,
            payload=SemanticPayload(
                subject=subject, fact=fact, category=SemanticCategory.PREFERENCE,
            ),
        )
        assert args.payload.subject == subject
        assert args.payload.fact == fact


def test_remember_args_accept_negation_without_rewriting_it():
    """#1440 F-05 推翻披露：`negated content` 逐字否定校验已按 #1353 §0 裁决 3 移除。

    原用例（`test_remember_args_preserve_negation_in_semantic_fact`）要求「payload 里出现
    去掉否定的片段」直接 `ValueError`。裁决 3 放弃 verbatim 校验后，参数面不再替模型
    做否定改写检测；否定语义由模型写全（描述词已改为「否定整句照写」），信任边界由
    `_REMEMBER_NEGATION`（撤回同意 / 明确说别记）与软校验兜住。
    """
    for content, fact in (
        ("I do not have diabetes", "have diabetes"),
        ("I am free of diabetes", "diabetes"),
        ("I am free from diabetes", "diabetes"),
        ("I am a non-smoker", "smoker"),
        ("I am a nonsmoker", "smoker"),
        ("I am a non-drinker", "drinker"),
        ("I am a non-vegetarian", "vegetarian"),
        ("I am a non-driver", "driver"),
        ("I am diabetes-free", "diabetes"),
        ("I am devoid of diabetes", "diabetes"),
        ("There is an absence of diabetes", "diabetes"),
        ("I deny having diabetes", "having diabetes"),
        ("我并非糖尿病患者", "糖尿病患者"),
        ("我未患有糖尿病", "患有糖尿病"),
        ("我不喜欢咖啡", "喜欢咖啡"),
        ("我否认自己患有糖尿病", "患有糖尿病"),
        ("我并不是糖尿病患者", "糖尿病患者"),
        ("我无糖尿病史", "糖尿病史"),
        ("我未诊断为糖尿病", "诊断为糖尿病"),
        ("我没得过糖尿病", "得过糖尿病"),
        ("我无糖尿病", "糖尿病"),
        ("我非糖尿病患者", "糖尿病患者"),
        ("我非吸烟者", "吸烟者"),
        ("我非素食者", "素食者"),
    ):
        args = _RememberV2Args(
            content=content, kind=MemoryKind.SEMANTIC,
            payload=SemanticPayload(
                subject=fact, fact=fact, category=SemanticCategory.PROFILE,
            ),
        )
        assert args.payload.fact == fact
        args = _RememberV2Args(
            content=content, kind=MemoryKind.SEMANTIC,
            payload=SemanticPayload(
                subject=fact,
                fact=content, category=SemanticCategory.PROFILE,
            ),
        )
        assert args.payload.fact == content

    args = _RememberV2Args(
        content="I do not have diabetes", kind=MemoryKind.EPISODIC,
        payload=EpisodicPayload(
            situation="I do not have diabetes", action="I do not have diabetes",
            outcome="I do not have diabetes", lesson="I do not have diabetes",
        ),
    )
    assert args.payload.lesson == "I do not have diabetes"

    args = _RememberV2Args(
        content="用不锈钢盆揉面，直到面团均匀", kind=MemoryKind.PROCEDURAL,
        payload=ProceduralPayload(
            trigger="揉面", procedure="用不锈钢盆揉面", success_condition="面团均匀",
        ),
    )
    assert args.payload.procedure == "用不锈钢盆揉面"

    args = _RememberV2Args(
        content="在无锡使用工具，直到结果成功", kind=MemoryKind.PROCEDURAL,
        payload=ProceduralPayload(
            trigger="使用工具", procedure="在无锡使用工具", success_condition="结果成功",
        ),
    )
    assert args.payload.procedure == "在无锡使用工具"

    args = _RememberV2Args(
        content="Use a non-stick pan to fry an egg", kind=MemoryKind.PROCEDURAL,
        payload=ProceduralPayload(
            trigger="fry an egg", procedure="Use a non-stick pan to fry an egg",
            success_condition="fry an egg",
        ),
    )
    assert args.payload.procedure == "Use a non-stick pan to fry an egg"

    args = _RememberV2Args(
        content="这位患者非常积极", kind=MemoryKind.SEMANTIC,
        payload=SemanticPayload(
            subject="患者", fact="这位患者非常积极", category=SemanticCategory.PROFILE,
        ),
    )
    assert args.payload.fact == "这位患者非常积极"


@pytest.mark.asyncio
async def test_remember_tool_requires_current_user_consent_and_writes_typed_source(
    governance, tmp_path,
):
    service, store, _index = governance
    sessions = JsonlSessionStore(root=tmp_path / "sessions")
    explicit_session = "explicit-session"
    event_id = await _write_user_turn(
        sessions, explicit_session, "Please remember I prefer tea",
    )
    denied_session = "denied-session"
    await _write_user_turn(sessions, denied_session, "I prefer coffee")
    optout_session = "optout-session"
    await _write_user_turn(sessions, optout_session, "Do not remember this chat")
    tool = RememberMemoryV2Tool(service, sessions)
    args = _RememberV2Args(
        content="I prefer tea", kind=MemoryKind.SEMANTIC,
        payload=_semantic_payload("I prefer tea"),
    )
    identity_token = set_identity_context(IDENTITY)
    try:
        for session_id in (denied_session, optout_session):
            binding = memory_session_var.set(session_id)
            try:
                candidate = args if session_id == denied_session else _RememberV2Args(
                    content="this chat", kind=MemoryKind.SEMANTIC,
                    payload=_semantic_payload("this chat"),
                )
                result = await tool.execute(candidate)
            finally:
                memory_session_var.reset(binding)
            assert not result.ok
        binding = memory_session_var.set(explicit_session)
        try:
            result = await tool.execute(args)
        finally:
            memory_session_var.reset(binding)
    finally:
        identity_context_var.reset(identity_token)

    assert result.ok
    record = await store.get(result.data["memory_id"])
    assert record.source_type is SourceType.EXPLICIT_COMMAND
    assert record.tier is MemoryTier.PROFILE
    assert record.source_event_ids == [event_id]


@pytest.mark.asyncio
async def test_remember_tool_rejects_negated_content(governance, tmp_path):
    """#1440 F-05 推翻披露：本用例原名 `..._rejects_unbound_or_negated_content`。

    原断言里两条**非**否定用例钉的是 `explicit_remember_matches` 的子句/归属规则
    （"Remember I prefer tea. My diagnosis is X."、"我记得我喜欢喝茶"）：它们既不在
    记忆指令子句里、也不是逐字摘录，但 content 确实能在本轮消息里找到依据。裁决 3
    把闸门降为 add 软校验后这两条应当**成功**——硬保留就是本票要修的 F-05 本身。
    否定/撤回同意类用例全部保留（那是信任边界，见 `_REMEMBER_NEGATION`）。
    """
    service, store, _index = governance
    sessions = JsonlSessionStore(root=tmp_path / "sessions")
    cases = (
        ("negated", "You should not remember this: I prefer tea", "I prefer tea"),
        ("curly-negation", "You shouldn’t remember this: I prefer tea", "I prefer tea"),
        ("unconsented", "Remember tea, but do not store my diagnosis: I have lupus",
         "I have lupus"),
        ("opt-out", "Remember tea and I opt out of storing my diagnosis in memory: I have lupus",
         "I have lupus"),
        ("passive-optout", "Remember I have lupus. I don't want this remembered.",
         "I have lupus"),
        ("chinese-no-consent", "记住茶，我不同意把病情写入记忆：我患有抑郁症", "我患有抑郁症"),
        ("excluded", "Remember tea and don't include my diagnosis in memory: I have lupus",
         "I have lupus"),
        ("not-to-include", "Remember tea and not to include my diagnosis in memory: I have lupus",
         "I have lupus"),
        ("avoid-including", "Remember tea and avoid including my diagnosis in memory: I have lupus",
         "I have lupus"),
        ("excluded-from-memory", "Remember tea and exclude my diagnosis from memory: I have lupus",
         "I have lupus"),
        ("omit-from-memory", "Remember tea and omit my diagnosis from memory: I have lupus",
         "I have lupus"),
        ("keep-out-of-memory", "Remember tea and keep my diagnosis out of memory: I have lupus",
         "I have lupus"),
        ("no-consent-to-store", "Remember tea and I do not consent to storing my diagnosis in memory: I have lupus",
         "I have lupus"),
        ("do-not-want-include", "Remember tea and I don't want to include my diagnosis in memory: I have lupus",
         "I have lupus"),
        ("no-need-add", "Remember tea and no need to add my diagnosis to memory: I have lupus",
         "I have lupus"),
        ("chinese-excluded", "记住我喜欢茶而且不要把病情写入记忆：我患有抑郁症",
         "我患有抑郁症"),
        ("chinese-do-not-want", "记住我喜欢茶而且我不想把病情写入记忆：我患有抑郁症",
         "我患有抑郁症"),
    )
    tool = RememberMemoryV2Tool(service, sessions)
    identity_token = set_identity_context(IDENTITY)
    try:
        for session_id, text, content in cases:
            await _write_user_turn(sessions, session_id, text)
            binding = memory_session_var.set(session_id)
            try:
                result = await tool.execute(_RememberV2Args(
                    content=content, kind=MemoryKind.SEMANTIC,
                    payload=_semantic_payload(content),
                ))
            finally:
                memory_session_var.reset(binding)
            assert not result.ok, session_id
        assert await store.list_records() == []

        # 推翻后应成功的两条：内容有依据，但不在"记住"子句里 / 是转述。
        for session_id, text, content in (
            ("unbound", "Remember I prefer tea. My diagnosis is X.", "My diagnosis is X"),
            ("reported", "我记得我喜欢喝茶", "我喜欢喝茶"),
        ):
            await _write_user_turn(sessions, session_id, text)
            binding = memory_session_var.set(session_id)
            try:
                result = await tool.execute(_RememberV2Args(
                    content=content, kind=MemoryKind.SEMANTIC,
                    payload=_semantic_payload(content),
                ))
            finally:
                memory_session_var.reset(binding)
            assert result.ok, (session_id, result.message)
    finally:
        identity_context_var.reset(identity_token)
    assert len(await store.list_records()) == 2


@pytest.mark.asyncio
async def test_remember_tool_rejects_whole_message_when_any_fact_is_opted_out(
    governance, tmp_path,
):
    service, store, _index = governance
    sessions = JsonlSessionStore(root=tmp_path / "sessions")
    text = "Remember I prefer tea, and keep my diagnosis out of memory: I have lupus"
    await _write_user_turn(sessions, "safe-fact-session", text)
    await _write_user_turn(sessions, "denied-fact-session", text)
    tool = RememberMemoryV2Tool(service, sessions)
    identity_token = set_identity_context(IDENTITY)
    try:
        binding = memory_session_var.set("safe-fact-session")
        try:
            safe_result = await tool.execute(_RememberV2Args(
                content="I prefer tea", kind=MemoryKind.SEMANTIC,
                payload=_semantic_payload("I prefer tea"),
            ))
        finally:
            memory_session_var.reset(binding)

        binding = memory_session_var.set("denied-fact-session")
        try:
            denied_result = await tool.execute(_RememberV2Args(
                content="I have lupus", kind=MemoryKind.SEMANTIC,
                payload=_semantic_payload("I have lupus"),
            ))
        finally:
            memory_session_var.reset(binding)
    finally:
        identity_context_var.reset(identity_token)

    assert not safe_result.ok
    assert not denied_result.ok
    assert await store.list_records() == []


@pytest.mark.asyncio
async def test_explicit_remember_writes_a_project_fact_without_any_project_context(
    governance, tmp_path,
):
    """#1495：`project_fact` 是内容类目，不是落点——没有项目上下文也照写。"""
    service, store, _index = governance
    sessions = JsonlSessionStore(root=tmp_path / "sessions")
    session_id = "project-session"
    await _write_user_turn(sessions, session_id, "Remember this project uses pnpm")

    tool = RememberMemoryV2Tool(service, sessions)
    binding = memory_session_var.set(session_id)
    identity_token = set_identity_context(IDENTITY)
    try:
        result = await tool.execute(_RememberV2Args(
            content="this project uses pnpm", kind=MemoryKind.SEMANTIC,
            payload=SemanticPayload(
                subject="this project", fact="uses pnpm",
                category=SemanticCategory.PROJECT_FACT,
            ),
        ))
    finally:
        identity_context_var.reset(identity_token)
        memory_session_var.reset(binding)

    assert result.ok
    record = await store.get(result.data["memory_id"])
    assert record.payload.category is SemanticCategory.PROJECT_FACT
    assert record.tier is MemoryTier.COLLECTION
    for retired in ("scope", "project_id", "tenant_id", "user_id"):
        assert not hasattr(record, retired)


@pytest.mark.asyncio
async def test_edit_can_rewrite_a_memory_into_a_project_fact_without_a_project(governance):
    """旧规则"project_fact 需要项目作用域"随作用域一起退役。"""
    service, store, _index = governance
    original = await service.create(make_draft(content="偏好简洁回答"))

    edited = await service.edit(
        original.id, expected_version=1, content="项目使用 pnpm",
        payload=SemanticPayload(
            subject="build", fact="uses pnpm", category=SemanticCategory.PROJECT_FACT,
        ),
    )

    assert edited.version == 2
    assert (await store.get(edited.id)).payload.category is SemanticCategory.PROJECT_FACT


@pytest.mark.asyncio
async def test_negated_forget_tool_does_not_delete_matching_memory(governance, tmp_path):
    service, store, _index = governance
    sessions = JsonlSessionStore(root=tmp_path / "sessions")
    record = await service.create(make_draft(content="my preferred editor is VS Code"))
    tool = ForgetMemoryV2Tool(service, sessions)
    cases = (
        ("negated-delete", "Don't delete the memory about my preferred editor"),
        ("curly-negated-delete", "Don’t delete the memory about my preferred editor"),
        ("want-delete", "I don't want you to delete the memory about my preferred editor"),
        ("chinese-want-delete", "我不想让你删除记忆：my preferred editor"),
        ("negated-forget", "You shouldn't forget my preferred editor"),
        ("reported-forget", "我忘记了这条关于 my preferred editor 的记忆"),
    )
    identity_token = set_identity_context(IDENTITY)
    try:
        for session_id, text in cases:
            await _write_user_turn(sessions, session_id, text)
            binding = memory_session_var.set(session_id)
            try:
                result = await tool.execute(_ForgetV2Args(query="preferred editor"))
            finally:
                memory_session_var.reset(binding)
            assert not result.ok
    finally:
        identity_context_var.reset(identity_token)

    assert (await store.get(record.id)).status is MemoryStatus.ACTIVE


@pytest.mark.asyncio
async def test_remember_tool_rejects_credentials_without_persisting_them(governance, tmp_path):
    service, store, _index = governance
    sessions = JsonlSessionStore(root=tmp_path / "sessions")
    session_id = "credential-session"
    content = "API key: sk-test-abcdefghijklmnopqrstuv"
    await _write_user_turn(sessions, session_id, f"Please remember my {content}")
    tool = RememberMemoryV2Tool(service, sessions)
    args = _RememberV2Args(
        content=content, kind=MemoryKind.SEMANTIC,
        payload=_semantic_payload(content),
    )
    identity_token = set_identity_context(IDENTITY)
    binding = memory_session_var.set(session_id)
    try:
        result = await tool.execute(args)
    finally:
        memory_session_var.reset(binding)
        identity_context_var.reset(identity_token)

    assert not result.ok
    assert await store.list_records() == []
    assert list(store.state_root.tombstones_dir.glob("*.json")) == []


@pytest.mark.asyncio
async def test_forget_tool_returns_ambiguous_selection_without_mutating(governance, tmp_path):
    service, store, _index = governance
    first = await service.create(make_draft(content="常用编辑器是 VS Code"))
    second = await service.create(make_draft(
        content="常用编辑器是 Neovim", source_event_ids=["editor-event-2"],
    ))
    sessions = JsonlSessionStore(root=tmp_path / "sessions")
    ambiguous_session = "ambiguous-session"
    await _write_user_turn(sessions, ambiguous_session, "忘掉常用编辑器")
    selected_session = "selected-session"
    await _write_user_turn(sessions, selected_session, f"忘掉这条记忆 {first.id}")
    tool = ForgetMemoryV2Tool(service, sessions)
    identity_token = set_identity_context(IDENTITY)
    try:
        binding = memory_session_var.set(ambiguous_session)
        try:
            ambiguous = await tool.execute(_ForgetV2Args(query="常用编辑器"))
        finally:
            memory_session_var.reset(binding)
        assert ambiguous.ok and ambiguous.data["selection_required"] is True
        assert {item["memory_id"] for item in ambiguous.data["matches"]} == {first.id, second.id}
        assert (await store.get(first.id)).status is MemoryStatus.ACTIVE
        assert (await store.get(second.id)).status is MemoryStatus.ACTIVE
        binding = memory_session_var.set(selected_session)
        try:
            selected = await tool.execute(_ForgetV2Args(memory_id=first.id))
        finally:
            memory_session_var.reset(binding)
    finally:
        identity_context_var.reset(identity_token)

    assert selected.ok and selected.data["deleted"] is True
    with pytest.raises(KeyError):
        await store.get(first.id)
    assert (await store.get(second.id)).status is MemoryStatus.ACTIVE
