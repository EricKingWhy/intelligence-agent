"""#1495 单元一/二：当前读面 = 文件事实；身份/scope 路由显式退役。

判据来源（Issue #1495 四条 AC）：

- AC1：Markdown 独有的已批事实可 search / list / 治理 / 新会话注入；旧 DB 独有内容
  不作为 current 返回，也不自动复活；当前读面与 entry / revision 一致。
- AC2：新会话读新文件，同会话继续冻结 snapshot（文件之外的写不改注入）。
- AC3：活 Memory 路径不再传播旧三元键或 scope；旧参数是**显式兼容错误**，不是静默全局查询。
- AC4：墓碑重放拒绝、清空可重建检索后同集合可恢复；revision 不跨重建保持（AC4-A：版本从 1 起算）。

这里只通过装配好的 service（真 `build_memory_v2_service`）与真 markdown 文件断言，
不碰 SQLite 内部——"文件是当前事实"必须能从公开读面观察到。
"""

from __future__ import annotations

from pathlib import Path

import pytest
import pytest_asyncio

from agent_harness.config import Settings
from agent_harness.memory.v2 import assembly
from agent_harness.memory.v2.markdown_store import ENTRY_DELIMITER
from agent_harness.memory.v2.recall import MemoryV2ContextProvider
from agent_harness.memory.v2.types import (
    EvidenceItem,
    MemoryDraftV2,
    MemoryKind,
    MemoryRoutingRetired,
    SemanticCategory,
    SemanticPayload,
    SourceType,
)
from tests.conftest import make_session

pytestmark = pytest.mark.asyncio

MEMORY_ENTRY = "部署时始终先跑数据库迁移再启动服务"
USER_ENTRY = "用户偏好用中文写提交信息"


@pytest_asyncio.fixture
async def built(tmp_path: Path) -> tuple[assembly.MemoryV2Service, Settings]:
    settings = Settings(
        _env_file=None, workspace_dir=str(tmp_path / "workspace"), model_api_key="sk-test")
    service = await assembly.build_memory_v2_service(settings)
    return service, settings


def _file(settings: Settings, target: str) -> Path:
    name = "USER.md" if target == "user" else "MEMORY.md"
    return Path(settings.workspace_dir) / assembly.MEMORIES_DIRECTORY_NAME / name


def _draft(content: str) -> MemoryDraftV2:
    """一条合法的手工写入意图（无 session 的 user_edit 才允许空 provenance）。"""
    return MemoryDraftV2(
        kind=MemoryKind.SEMANTIC, content=content,
        payload=SemanticPayload(
            kind="semantic", subject="环境与约定", fact=content,
            category=SemanticCategory.CONSTRAINT),
        importance=0.8, strength=0.8, source_type=SourceType.USER_EDIT,
        evidence=[EvidenceItem(role="user_edit", excerpt="", hash="0" * 64)],
    )


def _append(settings: Settings, target: str, entry: str) -> None:
    """在 commit seam **之外**写文件：身份映射 apply / 用户手改都是这条路。"""
    path = _file(settings, target)
    path.parent.mkdir(parents=True, exist_ok=True)
    current = path.read_text(encoding="utf-8").strip() if path.exists() else ""
    entries = [item for item in current.split(ENTRY_DELIMITER) if item.strip()]
    entries.append(entry)
    path.write_text(ENTRY_DELIMITER.join(entries), encoding="utf-8")


async def test_file_only_fact_is_listed_searched_and_governed(built) -> None:
    """AC1：只在文件里的已批事实必须能 list / search / 治理删除。"""
    service, settings = built
    _append(settings, "memory", MEMORY_ENTRY)
    _append(settings, "user", USER_ENTRY)

    listed = await service.list_records(limit=50)
    assert [record.content for record in listed] == [MEMORY_ENTRY, USER_ENTRY]

    hits = await service.search("数据库迁移", limit=10)
    assert [record.content for record in hits] == [MEMORY_ENTRY]

    victim = next(record for record in listed if record.content == USER_ENTRY)
    receipt = await service.delete(victim.id)
    assert receipt.deleted is True
    assert USER_ENTRY not in _file(settings, "user").read_text(encoding="utf-8")
    assert [record.content for record in await service.list_records(limit=50)] == [MEMORY_ENTRY]


async def test_db_only_content_is_not_returned_as_current(built) -> None:
    """AC1：不在文件里的旧记录不是 current（可以留在历史里解释，但不能冒充当前事实）。"""
    service, settings = built
    _append(settings, "memory", MEMORY_ENTRY)
    created = await service.create(_draft("这条只在库里出现过"))
    assert [record.content for record in await service.list_records(limit=50)] == [
        MEMORY_ENTRY, "这条只在库里出现过"]

    # 用户手改删掉那条正文（没有经过任何 API）——库里仍有 active 行。
    _file(settings, "memory").write_text(MEMORY_ENTRY, encoding="utf-8")
    assert [record.content for record in await service.list_records(limit=50)] == [MEMORY_ENTRY]
    assert await service.search("只在库里出现过", limit=10) == []
    # 不自动复活：再读几次仍然不在当前集合里（读面不会顺手把它投影回来）。
    assert [record.content for record in await service.list_records(limit=50)] == [MEMORY_ENTRY]
    # 历史仍可解释这条 id（它不是当前事实，但版本链还在）。
    assert (await service.read(created.id)).content == "这条只在库里出现过"


async def test_update_invalidate_and_bulk_delete_work_on_file_only_facts(built) -> None:
    """AC1 治理面：文件独有事实（没有 API 写过）也要能 update / invalidate / bulk_delete。"""
    service, settings = built
    _append(settings, "memory", MEMORY_ENTRY)
    _append(settings, "user", USER_ENTRY)

    listed = await service.list_records(limit=50)
    edited = next(record for record in listed if record.content == MEMORY_ENTRY)
    updated = await service.update(edited.id, _draft("改过的部署约定"))
    assert updated.version == 2
    memory_text = _file(settings, "memory").read_text(encoding="utf-8")
    assert "改过的部署约定" in memory_text and MEMORY_ENTRY not in memory_text

    # invalidate 走文件路径：来源是 automatic 的行（后台写入），撤回要把文件里的条目一并拿掉。
    automatic = MemoryDraftV2(
        kind=MemoryKind.SEMANTIC, content="后台写进文件的一条",
        payload=SemanticPayload(
            kind="semantic", subject="环境与约定", fact="后台写进文件的一条",
            category=SemanticCategory.CONSTRAINT),
        importance=0.5, strength=0.5, source_type=SourceType.AUTOMATIC,
        source_session_id="sess-invalidate", source_event_ids=["evt-invalidate"],
        evidence=[EvidenceItem(role="tool", excerpt="", hash="1" * 64)])
    pending = await service.create(automatic)
    await service.invalidate(pending.id)
    memory_text = _file(settings, "memory").read_text(encoding="utf-8")
    assert "后台写进文件的一条" not in memory_text
    assert [record.content for record in await service.list_records(limit=50)] == [
        "改过的部署约定", USER_ENTRY]

    _append(settings, "memory", "批量删除的另一条")
    receipts = await service.bulk_delete(kind=MemoryKind.SEMANTIC)
    assert receipts
    assert await service.list_records(limit=50) == []
    assert _file(settings, "memory").read_text(encoding="utf-8").strip() == ""


async def test_current_read_surface_matches_revision(built) -> None:
    """AC1：读面返回的版本就是记录 revision，不是另编一份。"""
    service, _settings = built
    created = await service.create(_draft("初始说法"))
    named = await service.read(created.id)
    assert named.version == created.version
    listed = await service.list_records(limit=10)
    assert [(record.id, record.version) for record in listed] == [(created.id, created.version)]


async def test_routing_parameters_are_explicitly_retired(built) -> None:
    """AC3：旧 scope/project 参数是显式兼容错误，绝不静默变成全局查询。"""
    service, _settings = built
    with pytest.raises(MemoryRoutingRetired):
        await service.list_records(scope="project", limit=10)  # type: ignore[call-arg]
    with pytest.raises(MemoryRoutingRetired):
        await service.list_records(project_id="proj-1", limit=10)  # type: ignore[call-arg]
    with pytest.raises(MemoryRoutingRetired):
        await service.search("任意", scope="user_global", limit=10)  # type: ignore[call-arg]


async def test_new_session_sees_current_file_and_same_session_stays_frozen(built) -> None:
    """AC2：新会话读新文件；同会话快照冻结，手改不改变本轮注入。"""
    service, settings = built
    _append(settings, "memory", MEMORY_ENTRY)
    provider = MemoryV2ContextProvider(service.markdown)
    # 两个 session 目录互不影响：快照冻结是按 session_id 存的。
    first = make_session(Path(settings.workspace_dir) / "sessions-a")
    second = make_session(Path(settings.workspace_dir) / "sessions-b")
    injected = "\n".join(str(message.content) for message in await provider.select(first, 100_000))
    assert MEMORY_ENTRY in injected

    _append(settings, "memory", "新会话才看得到的条目")
    frozen = "\n".join(str(message.content) for message in await provider.select(first, 100_000))
    assert "新会话才看得到的条目" not in frozen
    fresh = "\n".join(str(message.content) for message in await provider.select(second, 100_000))
    assert "新会话才看得到的条目" in fresh


async def test_small_budget_never_injects_half_an_entry(built) -> None:
    """AC2"预算回归"：预算极小时注入长度不超过换算上限且不含半条记忆（本预算下截断落在
    preamble 内，单条目超预算的硬切行为见 recall.py:_truncate_at_entry_boundary 的 ponytail
    注释）；非正预算不注入。"""
    service, settings = built
    _append(settings, "memory", MEMORY_ENTRY)
    provider = MemoryV2ContextProvider(service.markdown)
    session = make_session(Path(settings.workspace_dir) / "sessions-budget")

    tiny = await provider.select(session, 5)
    tiny_text = tiny[0].content if tiny else ""
    assert len(tiny_text) <= 15
    assert MEMORY_ENTRY not in tiny_text
    # 半条条目比少给一条更糟：本条断言钉住 budget=5 的截断点落在条目之前（单条目超预算的
    # 硬切属设计取舍，见 recall.py）。
    assert not any(
        MEMORY_ENTRY[:cut] in tiny_text for cut in range(2, len(MEMORY_ENTRY)))

    whole = await provider.select(session, 100_000)
    assert MEMORY_ENTRY in (whole[0].content if whole else "")
    assert await provider.select(session, 0) == []
    assert await provider.select(session, -5) == []


async def test_query_shapes_still_match_and_no_scope_score_is_fabricated(built) -> None:
    """AC2：中英文 / 标点 / 分隔符 / 空查询的检索行为不变；排序解释里不伪造旧 scope 分。"""
    service, settings = built
    _append(settings, "memory", MEMORY_ENTRY)
    _append(settings, "memory", "Always run the database migration before starting the service.")

    assert [record.content for record in await service.search("数据库迁移", limit=10)] == [
        MEMORY_ENTRY]
    assert [record.content for record in await service.search("database migration", limit=10)] == [
        "Always run the database migration before starting the service."]
    # 标点在问题里只是分隔，不该让召回归零。
    assert MEMORY_ENTRY in [
        record.content for record in await service.search("数据库，迁移。", limit=10)]
    assert await service.search("", limit=10) == []
    assert await service.search("   ", limit=10) == []

    # 分隔符在文件里就是条目边界：手改写进分隔符会被读成两条独立事实，
    # 而不是一条把邻居粘在里面的长正文。
    _append(settings, "memory", f"分隔符前半{ENTRY_DELIMITER}分隔符后半")
    contents = [record.content for record in await service.list_records(limit=50)]
    assert "分隔符前半" in contents and "分隔符后半" in contents
    assert all(ENTRY_DELIMITER not in content for content in contents)

    ranked = await service.hybrid_search("数据库迁移", limit=5)
    explanation = ranked[0].explanation
    assert "scope_weight" not in explanation
    assert explanation["ranking_version"] == "hybrid-v2"


async def test_rebuildable_retrieval_recovers_same_set_after_a_real_wipe(built) -> None:
    """AC4（选项 A「真清空，版本从 1 起算」）：删掉全部派生态文件后重建。

    文件（MEMORY.md / USER.md）是唯一权威，所以重建后**同集合**必须回来；派生层是
    可重建的，重建后 `id` 重新发号、`version` 从 1 起算——revision 不跨重建保持是
    设计本意（把 id/revision 写进 markdown 才能做到"同 revision"，本票明确不做）。
    """
    service, settings = built
    _append(settings, "memory", MEMORY_ENTRY)
    _append(settings, "user", USER_ENTRY)
    # 先经 API 把一条改到 version 2：重建后它必须从 1 重新起算（不是把 2 带过去）。
    created = await service.create(_draft("改之前的说法"))
    updated = await service.update(created.id, _draft("改后的说法"))
    assert updated.version == 2
    before = {record.content for record in await service.list_records(limit=50)}
    assert before == {MEMORY_ENTRY, USER_ENTRY, "改后的说法"}

    # 真清空：连 WAL / SHM 一起删。
    wiped = list(Path(settings.workspace_dir).glob("memory-v2.db*"))
    assert wiped, "派生态库文件应当存在于 workspace 根"
    for path in wiped:
        path.unlink()

    rebuilt = await assembly.build_memory_v2_service(settings)
    after = await rebuilt.list_records(limit=50)
    assert {record.content for record in after} == before
    assert [record.version for record in after] == [1] * len(before)
    assert [record.content for record in await rebuilt.search("数据库迁移", limit=10)] == [
        MEMORY_ENTRY]
