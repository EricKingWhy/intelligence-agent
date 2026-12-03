"""MEM-V2-1（#297）SQLite 权威存储与生命周期契约测试。

Seam：`SqliteMemoryV2Store` 的公开方法（§8.1 第 1 个 approved seam 的持久化半边）。
按垂直切片推进：一片测试 → 一片实现 → 下一片；每一片都先红后绿。

向量索引派生/relay 与 provider 边界在各自的 seam 上另测（`test_v2_index.py` /
`test_v2_capability.py`）。
"""

from __future__ import annotations

import asyncio
import sqlite3

import aiosqlite
import pytest
import pytest_asyncio

from agent_harness.memory.v2 import (
    MemoryKind,
    MemoryRecordV2,
    MemoryStatus,
    MemoryTier,
    SemanticCategory,
    SourceType,
)
from agent_harness.memory.v2.store import SqliteMemoryV2Store
from tests.memory.v2._records import make_draft, semantic_payload


@pytest_asyncio.fixture
async def store(tmp_path) -> SqliteMemoryV2Store:
    instance = SqliteMemoryV2Store(tmp_path / "memory-v2.db")
    await instance.initialize()
    return instance


# --------------------------------------------------------------------------------------
# 切片 1：create + get 往返（AC1）
# --------------------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "kind", [MemoryKind.SEMANTIC, MemoryKind.EPISODIC, MemoryKind.PROCEDURAL],
)
async def test_create_then_get_roundtrips_every_field(
    store: SqliteMemoryV2Store, kind: MemoryKind,
) -> None:
    created = await store.create(make_draft(kind=kind))

    fetched = await store.get(created.id)

    assert fetched == created
    assert fetched.kind is kind
    assert fetched.status is MemoryStatus.ACTIVE
    assert fetched.version == 1
    assert fetched.root_id == created.id
    assert fetched.created_at == fetched.updated_at
    for retired in ("tenant_id", "user_id", "project_id", "scope"):
        assert not hasattr(fetched, retired)


@pytest.mark.asyncio
async def test_create_stamps_identity_free_record_fields(
    store: SqliteMemoryV2Store,
) -> None:
    """id / root_id / version / 时间戳由存储层拥有：draft 里根本没有这些字段可传。"""
    created = await store.create(make_draft())
    assert created.id and created.root_id == created.id
    assert created.version == 1


@pytest.mark.asyncio
async def test_get_unknown_id_raises_key_error(store: SqliteMemoryV2Store) -> None:
    with pytest.raises(KeyError):
        await store.get("does-not-exist")


# --------------------------------------------------------------------------------------
# 切片 2：归属路由退役后的读取面（#1495 AC3）
# --------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_get_takes_no_identity_so_ownership_cannot_filter_a_read(
    store: SqliteMemoryV2Store,
) -> None:
    """#1495：`get` 只回答"这条记录存在吗"，不再接收身份。

    判别性：若 `get` 还留着身份参数，传进去的身份会静默生效、或静默忽略——两种都是
    路由残留。这里要求它干脆不接受第三个参数。
    """
    created = await store.create(make_draft())

    with pytest.raises(TypeError):
        await store.get(created.id, object())  # type: ignore[call-arg]

    assert (await store.get(created.id)).id == created.id


@pytest.mark.asyncio
async def test_project_record_is_readable_across_sessions(
    store: SqliteMemoryV2Store,
) -> None:
    """AC3：在会话 A 写入，会话 B 仍读得到——store 不把 session 当作用域。"""
    created = await store.create(
        make_draft(source_session_id="session-a"))

    assert (await store.get(created.id)).content == created.content


@pytest.mark.asyncio
async def test_a_project_category_fact_writes_without_any_routing_context(
    store: SqliteMemoryV2Store,
) -> None:
    """"项目事实"是内容分类，不是落点：写入不需要、也不接受项目 id。"""
    created = await store.create(make_draft(
        payload=semantic_payload(category=SemanticCategory.PROJECT_FACT),
        content="项目用游标分页",
    ))

    assert (await store.get(created.id)).content == "项目用游标分页"


# --------------------------------------------------------------------------------------
# 切片 3：版本与 supersession（AC4 / R3 / R4）
# --------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_update_creates_next_version_and_supersedes_previous(
    store: SqliteMemoryV2Store,
) -> None:
    first = await store.create(make_draft(content="初版事实"))

    second = await store.update(first.id, make_draft(content="修订后的事实"))

    assert second.root_id == first.root_id
    assert second.version == 2
    assert second.status is MemoryStatus.ACTIVE
    assert second.id != first.id

    superseded = await store.get(first.id)
    assert superseded.status is MemoryStatus.SUPERSEDED
    assert superseded.superseded_by == second.id
    assert superseded.content == "初版事实"  # 历史内容保留（§5.4.1）


@pytest.mark.asyncio
async def test_version_history_lists_all_versions_newest_first(
    store: SqliteMemoryV2Store,
) -> None:
    first = await store.create(make_draft(content="v1"))
    second = await store.update(first.id, make_draft(content="v2"))
    third = await store.update(second.id, make_draft(content="v3"))

    history = await store.list_versions(first.root_id)

    assert [record.version for record in history] == [3, 2, 1]
    assert [record.id for record in history] == [third.id, second.id, first.id]
    assert history[0].status is MemoryStatus.ACTIVE
    assert {record.status for record in history[1:]} == {MemoryStatus.SUPERSEDED}


@pytest.mark.asyncio
async def test_at_most_one_active_version_per_logical_memory(
    store: SqliteMemoryV2Store,
) -> None:
    first = await store.create(make_draft(content="v1"))
    second = await store.update(first.id, make_draft(content="v2"))
    third = await store.update(second.id, make_draft(content="v3"))

    actives = await store.active_records()

    assert [record.id for record in actives] == [third.id]


@pytest.mark.asyncio
async def test_at_most_one_active_is_enforced_by_the_partial_index_itself(
    store: SqliteMemoryV2Store,
) -> None:
    """R4 的第二层保险：**绕过 store** 直接插第二条 active 也会被数据库拒绝。

    判别性：并发用例 `test_concurrent_updates_leave_exactly_one_active_version` 的两个写者
    派生的是**同一个**目标版本，先被表级 `UNIQUE(root_id, version)` 接住——把它当作
    "部分唯一索引 `memory_v2_one_active` 的判别性测试"是过强的声明（2026-09-24 修后重审
    Spec 轴指出，用原始 SQL 探针复核成立）。真正只有那个部分索引能接住的是
    「同 `root_id`、**版本不同**、两条都 `active`」这种行：本用例走原始 SQL 造它，
    变异验证里把索引改成非唯一（`DROP INDEX` 等价）时该插入会**成功** ⇒ 该用例变红。
    """
    created = await store.create(make_draft())
    async with aiosqlite.connect(store.database_path) as connection:
        cursor = await connection.execute(
            "SELECT * FROM memory_v2_records WHERE memory_id=?", (created.id,))
        columns = [description[0] for description in cursor.description]
        row = dict(zip(columns, await cursor.fetchone()))
    row["memory_id"] = "mem-illegal-second-active"
    row["version"] += 1

    with pytest.raises(sqlite3.IntegrityError):
        async with aiosqlite.connect(store.database_path) as connection:
            await connection.execute(
                f"INSERT INTO memory_v2_records ({', '.join(columns)}) "
                f"VALUES ({', '.join('?' for _ in columns)})",
                tuple(row[name] for name in columns))
            await connection.commit()


@pytest.mark.asyncio
async def test_automatic_evidence_cannot_supersede_a_user_edited_memory(
    store: SqliteMemoryV2Store,
) -> None:
    """#1495 后 `update` 不再有归属判定；留下的写保护是**来源权威**，不是身份。"""
    first = await store.create(make_draft(source_type=SourceType.USER_EDIT))
    with pytest.raises(PermissionError):
        await store.update(first.id, make_draft(content="自动证据想改写"))


@pytest.mark.asyncio
async def test_update_rejects_record_that_is_not_active(
    store: SqliteMemoryV2Store,
) -> None:
    first = await store.create(make_draft(content="v1"))
    second = await store.update(first.id, make_draft(content="v2"))
    with pytest.raises(ValueError):
        await store.update(first.id, make_draft(content="基于过期版本的分支"))
    assert (await store.get(second.id)).version == 2


@pytest.mark.asyncio
async def test_version_history_of_an_unknown_root_raises_key_error(
    store: SqliteMemoryV2Store,
) -> None:
    await store.create(make_draft())
    with pytest.raises(KeyError):
        await store.list_versions("no-such-root")


# --------------------------------------------------------------------------------------
# 切片 4：invalidation 与 active 检索面（AC5 / §5.4.2）
# --------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_invalidate_removes_from_active_but_keeps_history(
    store: SqliteMemoryV2Store,
) -> None:
    created = await store.create(make_draft(content="后来不再成立"))

    invalidated = await store.invalidate(created.id)

    assert invalidated.status is MemoryStatus.INVALIDATED
    assert invalidated.invalidated_at is not None
    assert await store.active_records() == []
    assert (await store.get(created.id)).content == "后来不再成立"


@pytest.mark.asyncio
async def test_invalidate_is_rejected_for_non_active_record(
    store: SqliteMemoryV2Store,
) -> None:
    first = await store.create(make_draft(content="v1"))
    second = await store.update(first.id, make_draft(content="v2"))
    with pytest.raises(ValueError):
        await store.invalidate(first.id)
    assert (await store.get(second.id)).status is MemoryStatus.ACTIVE


@pytest.mark.asyncio
async def test_automatic_evidence_cannot_invalidate_a_user_edited_memory(
    store: SqliteMemoryV2Store,
) -> None:
    created = await store.create(make_draft(source_type=SourceType.USER_EDIT))
    with pytest.raises(PermissionError):
        await store.invalidate(created.id)


@pytest.mark.asyncio
async def test_active_records_returns_every_active_row_without_routing_filters(
    store: SqliteMemoryV2Store,
) -> None:
    """#1495：store 的 active 读面是纯派生态投影，不再按归属过滤。

    是不是**当前事实**由 `MemoryV2Service.current_records` 对着两个内容文件判定；
    把归属过滤留在 store 会让"库里有、文件里没有"的旧行继续冒充当前。
    """
    first = await store.create(make_draft(content="全局偏好"))
    second = await store.create(make_draft(content="项目事实"))

    visible = await store.active_records()

    assert [record.id for record in visible] == [second.id, first.id]


@pytest.mark.asyncio
async def test_active_records_does_not_accept_identity_or_scope_arguments(
    store: SqliteMemoryV2Store,
) -> None:
    """旧调用点必须得到 `TypeError`，而不是被静默降级成全局查询。"""
    await store.create(make_draft())

    with pytest.raises(TypeError):
        await store.active_records(identity=object())  # type: ignore[call-arg]


@pytest.mark.asyncio
async def test_profile_tier_roundtrips_through_the_store(store: SqliteMemoryV2Store) -> None:
    """`profile` 是 user_global 的 semantic 专属档位（§4.2）——经存储往返必须原样保留。"""
    created = await store.create(
        make_draft(tier=MemoryTier.PROFILE, content="用户偏好简洁回答"))

    assert created.tier is MemoryTier.PROFILE
    assert (await store.get(created.id)).tier is MemoryTier.PROFILE
    assert [record.tier for record in await store.active_records()] == [
        MemoryTier.PROFILE,
    ]


# --------------------------------------------------------------------------------------
# 切片 5：派生索引的 outbox 入队（AC6 前半 / §6.6）
# --------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_create_enqueues_one_upsert(store: SqliteMemoryV2Store) -> None:
    created = await store.create(make_draft())
    pending = await store.pending()
    assert [(change.operation, change.memory_id) for change in pending] == [("upsert", created.id)]
    assert pending[0].record == created


@pytest.mark.asyncio
async def test_update_enqueues_upsert_for_new_version_and_delete_for_old(
    store: SqliteMemoryV2Store,
) -> None:
    first = await store.create(make_draft(content="v1"))
    await store.acknowledge((await store.pending())[0])  # 清掉 create 的那条

    second = await store.update(first.id, make_draft(content="v2"))

    pending = await store.pending()
    assert {(change.operation, change.memory_id) for change in pending} == {
        ("upsert", second.id), ("delete", first.id),
    }


@pytest.mark.asyncio
async def test_invalidate_enqueues_delete(store: SqliteMemoryV2Store) -> None:
    created = await store.create(make_draft())
    await store.acknowledge((await store.pending())[0])

    await store.invalidate(created.id)

    pending = await store.pending()
    assert [(change.operation, change.memory_id) for change in pending] == [("delete", created.id)]
    assert pending[0].record is None


@pytest.mark.asyncio
async def test_acknowledge_matches_revision_and_is_idempotent(
    store: SqliteMemoryV2Store,
) -> None:
    await store.create(make_draft())
    change = (await store.pending())[0]

    assert await store.acknowledge(change) is True
    assert await store.acknowledge(change) is False  # 第二次：已经 ack 过，不重复计数
    assert await store.pending() == []


@pytest.mark.asyncio
async def test_pending_carries_no_routing_facts_just_memory_id_and_revision(
    store: SqliteMemoryV2Store,
) -> None:
    """#1495：outbox 不再携带身份/作用域列。

    判别性：`PendingMemoryChangeV2` 是 frozen slots dataclass——旧字段还在的话
    `hasattr` 会为真；去掉了就是 AttributeError。
    """
    created = await store.create(make_draft())
    change = (await store.pending())[0]

    assert change.memory_id == created.id
    assert change.revision
    assert change.record == created
    for retired in ("tenant_id", "user_id", "scope", "project_id"):
        assert not hasattr(change, retired)


# --------------------------------------------------------------------------------------
# 切片 6：并发写入下的 active 不变量（R3 / AC4）
# --------------------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_concurrent_updates_leave_exactly_one_active_version(
    store: SqliteMemoryV2Store,
) -> None:
    """R3 的保证在数据库层，不在调用方的纪律：两个写者同时基于 v1 派生下一版。

    胜者产出 v2。败者必然失败——要么读到的 v1 已被置 superseded（`_require_active`
    抛 ValueError），要么自己那条 INSERT 撞上 `memory_v2_one_active` 部分唯一索引
    （转成 ValueError）。两条路径都是 ValueError，所以断言不依赖调度顺序；
    败者事务整体回滚，因此胜者写下的 `superseded_by` 不会被改脏。
    """
    first = await store.create(make_draft(content="v1"))

    results = await asyncio.gather(
        store.update(first.id, make_draft(content="写者 A 的修订")),
        store.update(first.id, make_draft(content="写者 B 的修订")),
        return_exceptions=True,
    )

    winners = [result for result in results if isinstance(result, MemoryRecordV2)]
    failures = [result for result in results if isinstance(result, Exception)]
    assert len(winners) == 1, results
    assert [type(failure) for failure in failures] == [ValueError]

    winner = winners[0]
    assert winner.version == 2
    assert [record.id for record in await store.active_records()] == [winner.id]

    history = await store.list_versions(first.root_id)
    assert [(record.version, record.status) for record in history] == [
        (2, MemoryStatus.ACTIVE), (1, MemoryStatus.SUPERSEDED),
    ]
    assert history[1].superseded_by == winner.id


# --------------------------------------------------------------------------------------
# 切片 7：#1495 旧库升级——派生态表从三元路由形状搬成无路由形状（AC3）
# --------------------------------------------------------------------------------------

#: #1495 之前的派生态 DDL 原文**抄自那个版本**（`git show 9f00ec9ad:...store.py` 的 `_SCHEMA`），
#: 不是按今天的形状反推。升级迁移的输入就是这份真实旧形状。
_LEGACY_ROUTED_DDL = """
CREATE TABLE memory_v2_records (
    memory_id TEXT PRIMARY KEY, schema_version INTEGER NOT NULL,
    root_id TEXT NOT NULL, version INTEGER NOT NULL,
    kind TEXT NOT NULL, tier TEXT NOT NULL, scope TEXT NOT NULL,
    tenant_id TEXT NOT NULL, user_id TEXT NOT NULL, project_id TEXT,
    content TEXT NOT NULL, payload TEXT NOT NULL, status TEXT NOT NULL,
    importance REAL NOT NULL, strength REAL NOT NULL,
    source_type TEXT NOT NULL, source_session_id TEXT,
    source_event_ids TEXT NOT NULL, evidence TEXT NOT NULL,
    valid_at TEXT, invalidated_at TEXT, superseded_by TEXT,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    UNIQUE(root_id, version)
);
-- 两行都插进来再删掉第一行：m-1 因此落在 rowid=2，表里留下 rowid=1 的空洞。
-- FTS 的 rowid 映射带着这个空洞，重建记录表时若重新紧密编号就会与 FTS 错位，
-- 而行数比对（initialize 唯一的自检）看不出来。
INSERT INTO memory_v2_records VALUES
    ('m-0', 2, 'r-0', 1, 'semantic', 'collection', 'user_global',
     'tenant-a', 'user-a', 'proj-1', '待删除的占位',
     '{"kind":"semantic","subject":"占位","fact":"待删除的占位","category":"constraint"}',
     'active', 0.5, 0.5, 'automatic', 'sess-1', '["evt-1"]',
     '[{"role":"user","excerpt":"占位","hash":"h-1"}]', NULL, NULL, NULL,
     '2026-10-01T00:00:00+00:00', '2026-10-01T00:00:00+00:00');
INSERT INTO memory_v2_records VALUES
    ('m-1', 2, 'r-1', 1, 'semantic', 'collection', 'user_global',
     'tenant-a', 'user-a', 'proj-1', '部署环境是 Ubuntu 24.04',
     '{"kind":"semantic","subject":"环境","fact":"部署环境是 Ubuntu 24.04","category":"constraint"}',
     'active',
     0.5, 0.5, 'automatic', 'sess-1', '["evt-1"]',
     '[{"role":"user","excerpt":"部署环境","hash":"h-1"}]', NULL, NULL, NULL,
     '2026-10-01T00:00:00+00:00', '2026-10-01T00:00:00+00:00');
DELETE FROM memory_v2_records WHERE memory_id = 'm-0';
CREATE TABLE memory_v2_outbox (
    memory_id TEXT PRIMARY KEY, revision TEXT NOT NULL,
    operation TEXT NOT NULL CHECK (operation IN ('upsert', 'delete')),
    tenant_id TEXT NOT NULL, user_id TEXT NOT NULL,
    scope TEXT NOT NULL, project_id TEXT
);
INSERT INTO memory_v2_outbox VALUES ('m-1', 'rev-1', 'upsert', 'tenant-a', 'user-a', 'user_global', NULL);
CREATE TABLE memory_v2_projection_pending (
    tenant_id TEXT NOT NULL, user_id TEXT NOT NULL,
    target TEXT NOT NULL CHECK (target IN ('memory','user')),
    content_digest TEXT NOT NULL, content TEXT NOT NULL,
    session_id TEXT, event_id TEXT,
    attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT, updated_at TEXT NOT NULL,
    PRIMARY KEY (tenant_id, user_id, target, content_digest)
);
INSERT INTO memory_v2_projection_pending VALUES
    ('tenant-a', 'user-a', 'memory', 'digest-1', '待投影的正文', 'sess-1', 'evt-1', 2, NULL,
     '2026-10-01T00:00:00+00:00');
"""


@pytest.mark.asyncio
async def test_initialize_upgrades_a_pre_1495_database_off_identity_routing(
    tmp_path,
) -> None:
    """旧库启动即升级：路由列消失、行的内容/版本/待收敛账本一条不丢。

    `CREATE TABLE IF NOT EXISTS` 见到旧表会直接跳过，所以迁移**必须**在建 `_SCHEMA`
    之前把表换掉；否则路由列会永远留在库里（正是本票 AC3 要消灭的东西）。
    """
    database = tmp_path / "legacy.db"
    with sqlite3.connect(database) as connection:
        connection.executescript(_LEGACY_ROUTED_DDL)

    upgraded = SqliteMemoryV2Store(database)
    await upgraded.initialize()

    with sqlite3.connect(database) as connection:
        for table in ("memory_v2_records", "memory_v2_outbox", "memory_v2_projection_pending"):
            columns = {row[1] for row in connection.execute(f"PRAGMA table_info({table})")}
            assert not columns & {"tenant_id", "user_id", "scope", "project_id"}, (table, columns)

    [record] = await upgraded.active_records()
    assert (record.id, record.content, record.version) == ("m-1", "部署环境是 Ubuntu 24.04", 1)

    # FTS 仍按 rowid 指向**同一行**：遗留 rowid 空洞在新表里必须原样保留，
    # 否则检索会命中别人的记录（条数一样，行数比对发现不了）。
    with sqlite3.connect(database) as connection:
        assert connection.execute(
            "SELECT rowid FROM memory_v2_records WHERE memory_id='m-1'").fetchone()[0] == 2
    assert [record.id for record in await upgraded.keyword_search(
        ["部署环境"], limit=10)] == ["m-1"]

    # 两张待收敛账本按内容保留：升级不能把"还没投影出去"这件事吞掉。
    assert [(change.memory_id, change.operation.value)
            for change in await upgraded.pending(limit=10)] == [("m-1", "upsert")]
    assert [(row["target"], row["content"], row["attempts"])
            for row in await upgraded.pending_projections()] == [("memory", "待投影的正文", 2)]


#: #1495 P1-1：旧库的 projection_pending 主键是 (tenant, user, target, digest)，新表是
#: (target, digest)。多身份部署里同一段正文可以有两个待投影行——按内容合并后主键会撞，
#: 迁移必须先去重（保留重试次数最多的那条），否则 initialize 抛 IntegrityError、
#: memory 能力永久 INIT_FAILED。
_LEGACY_CROSS_IDENTITY_PENDING_DDL = """
CREATE TABLE memory_v2_records (
    memory_id TEXT PRIMARY KEY, schema_version INTEGER NOT NULL,
    root_id TEXT NOT NULL, version INTEGER NOT NULL,
    kind TEXT NOT NULL, tier TEXT NOT NULL, scope TEXT NOT NULL,
    tenant_id TEXT NOT NULL, user_id TEXT NOT NULL, project_id TEXT,
    content TEXT NOT NULL, payload TEXT NOT NULL, status TEXT NOT NULL,
    importance REAL NOT NULL, strength REAL NOT NULL,
    source_type TEXT NOT NULL, source_session_id TEXT,
    source_event_ids TEXT NOT NULL, evidence TEXT NOT NULL,
    valid_at TEXT, invalidated_at TEXT, superseded_by TEXT,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    UNIQUE(root_id, version)
);
CREATE TABLE memory_v2_outbox (
    memory_id TEXT PRIMARY KEY, revision TEXT NOT NULL,
    operation TEXT NOT NULL CHECK (operation IN ('upsert', 'delete')),
    tenant_id TEXT NOT NULL, user_id TEXT NOT NULL,
    scope TEXT NOT NULL, project_id TEXT
);
CREATE TABLE memory_v2_projection_pending (
    tenant_id TEXT NOT NULL, user_id TEXT NOT NULL,
    target TEXT NOT NULL CHECK (target IN ('memory','user')),
    content_digest TEXT NOT NULL, content TEXT NOT NULL,
    session_id TEXT, event_id TEXT,
    attempts INTEGER NOT NULL DEFAULT 0, last_error TEXT, updated_at TEXT NOT NULL,
    PRIMARY KEY (tenant_id, user_id, target, content_digest)
);
INSERT INTO memory_v2_projection_pending VALUES
    ('tenant-a', 'user-a', 'memory', 'digest-dup', '同一段正文', 'sess-1', 'evt-1', 1, NULL,
     '2026-10-01T00:00:00+00:00');
INSERT INTO memory_v2_projection_pending VALUES
    ('tenant-a', 'user-b', 'memory', 'digest-dup', '同一段正文', 'sess-2', 'evt-2', 3, 'busy',
     '2026-10-02T00:00:00+00:00');
"""


@pytest.mark.asyncio
async def test_initialize_merges_cross_identity_pending_rows_with_the_same_content(
    tmp_path,
) -> None:
    """P1-1：跨身份同名待投影行按内容合并成一条，initialize 不抛 IntegrityError。

    合并语义：同 target + 同正文 digest 就是同一条待办，保留重试次数最多的那条
    （attempts DESC，其次 updated_at DESC）——丢掉重试次数高的行会把"还没投影出去"
    的账本降级。
    """
    database = tmp_path / "legacy-dup.db"
    with sqlite3.connect(database) as connection:
        connection.executescript(_LEGACY_CROSS_IDENTITY_PENDING_DDL)

    upgraded = SqliteMemoryV2Store(database)
    await upgraded.initialize()
    # 可重入：同一棵旧库上的第二次启动也必须收敛（不能第一次留下半迁移状态）。
    await upgraded.initialize()

    rows = list(await upgraded.pending_projections())
    assert [(row["target"], row["content"], row["attempts"], row["event_id"])
            for row in rows] == [("memory", "同一段正文", 3, "evt-2")]
    with sqlite3.connect(database) as connection:
        columns = {row[1] for row in connection.execute(
            "PRAGMA table_info(memory_v2_projection_pending)")}
    assert not columns & {"tenant_id", "user_id", "scope", "project_id"}, columns
