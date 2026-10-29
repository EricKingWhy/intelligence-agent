"""MEM-V2-1 的 SQLite 记录存储：记录、版本生命周期与派生索引意图。

# 为什么是新表而不是扩 V1 的表

V1（`memory_records` / `memory_outbox`）由 #156/#158/#159 冻结，且 PRD §6.1 的
信封形状与 V1 的 `MemoryEntry`（generic content+metadata）不兼容：V1 没有
kind / payload / tier / version / status / provenance。就地改造会让
"V2 写入"和"V1 读取"在同一列上语义分叉，而 #297 的 Must Not Do 明确要求
V1 继续可运行。新表让两条路径各自完整，cutover（MEM-V2-7）才是一次干净的替换。

# 权威性（PRD §6.6）

SQLite 只保留 records / outbox / FTS 这类**可重建派生态**；操作状态（settings /
tombstone / staged / blocked / jobs / receipt）由 `memory-state/` 下的文件 owner 承载
（#1494 / ADR-0056 §3 / ADR-0058），不从 SQLite 重建。派生索引（进程内）同样可重建。
写入一律"记录行 + outbox 意图"同事务提交，索引由 relay 异步收敛
（见 `memory/v2/index.py`）——所以 `create/update/invalidate` 返回**不代表**
检索已更新。

# 版本与 active 不变量（R3/R4）

- 每个逻辑记忆（`root_id`）有单调递增的 `version`；
- **至多一个 active 版本**，由 SQLite 部分唯一索引 `memory_v2_one_active` 强制，
  而不是靠应用层自觉——并发写时由数据库拒绝，不会出现两条 active；
- `update` 先把旧 active 置为 `superseded`（并记 `superseded_by`）再插入新版本；
- `invalidate` 把 active 置为 `invalidated`，**保留内容**（§5.4.2 要求历史仍可读）。
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from typing import Any
from uuid import uuid4

import aiosqlite

from agent_harness.memory.v2._sqlite import connect, write_connection
from agent_harness.memory.v2.file_state import (
    MEMORY_STATE_DIRECTORY_NAME,
    MemoryStateRoot,
)
from agent_harness.memory.v2.markdown_store import entry_digest, target_for
from agent_harness.memory.v2.settings_store import FileMemorySettingsStore
from agent_harness.memory.v2.tombstones import FileTombstoneStore, TombstoneDraft
from agent_harness.memory.v2.types import (
    EvidenceItem,
    MemoryDraftV2,
    MemoryKind,
    MemoryRecordV2,
    MemorySettingsV2,
    MemoryStatus,
    MemoryTier,
    MemoryTombstoneV2,
    SourceType,
)
from agent_harness.storage.sqlite import retry_on_busy

logger = logging.getLogger(__name__)

#: 旧库（#1495 之前）的派生态表带 (tenant_id, user_id, scope, project_id)。切换后
#: 它们不再是任何读写的入口，但存量行必须能升级：`initialize()` 用
#: `_migrate_derived_schema` 原地重建这三张表（保留版本链），不做整库丢弃。
_LEGACY_ROUTING_COLUMNS = ("tenant_id", "user_id", "scope", "project_id")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS memory_v2_records (
    memory_id TEXT PRIMARY KEY, schema_version INTEGER NOT NULL,
    root_id TEXT NOT NULL, version INTEGER NOT NULL,
    kind TEXT NOT NULL, tier TEXT NOT NULL,
    content TEXT NOT NULL, payload TEXT NOT NULL, status TEXT NOT NULL,
    importance REAL NOT NULL, strength REAL NOT NULL,
    source_type TEXT NOT NULL, source_session_id TEXT,
    source_event_ids TEXT NOT NULL, evidence TEXT NOT NULL,
    valid_at TEXT, invalidated_at TEXT, superseded_by TEXT,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
    projection_source TEXT NOT NULL DEFAULT 'service',
    projection_target TEXT,
    UNIQUE(root_id, version)
);
CREATE UNIQUE INDEX IF NOT EXISTS memory_v2_one_active
    ON memory_v2_records(root_id) WHERE status = 'active';
-- #1437 F-06b：投影对账键上的部分唯一索引——**不在这里建**。它引用
-- `projection_source`，而旧库要等 `initialize()` 补列之后才有这一列；写进 `_SCHEMA`
-- 会让 `executescript` 在 ALTER 之前就炸（审查 Corr N1）。建索引的正文与键形状
-- 论证在 `_TOOL_PROJECTION_INDEX`。
CREATE TABLE IF NOT EXISTS memory_v2_outbox (
    memory_id TEXT PRIMARY KEY, revision TEXT NOT NULL,
    operation TEXT NOT NULL CHECK (operation IN ('upsert', 'delete'))
);
-- #1437 F-06：write-ahead 待投影账本。"markdown 已提交、记录还不存在"这个状态
-- `memory_v2_outbox` 表达不了（outbox 行恒与记录行同事务写），所以单列一张表。
-- 存 content 全文而不是只存摘要：drain 时 markdown 可能已被 replace/remove，
-- 账本必须记得"当初想投影什么"，再拿它去当前条目里核对。
CREATE TABLE IF NOT EXISTS memory_v2_projection_pending (
    target    TEXT NOT NULL CHECK (target IN ('memory','user')),
    content_digest TEXT NOT NULL,
    content   TEXT NOT NULL,
    session_id TEXT,
    event_id  TEXT,
    attempts  INTEGER NOT NULL DEFAULT 0,
    last_error TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (target, content_digest)
);
-- #1353 §5：词法检索腿的 FTS5 虚表（rowid = memory_v2_records.rowid）。
-- 只收 content：`keyword_search` 的语义就是"只搜规范内容"，不搜 payload/evidence。
-- 刻意**不是** `content='memory_v2_records'` 的外部内容表：CJK 需要逐字切分才能命中
-- （见 `_CJK_RUN`），而外部内容表会把原始 content 直接喂给分词器。代价是同步要显式做
-- ——写路径只有 `_insert` / `_delete_root_in` 两处，都在本模块内。
CREATE VIRTUAL TABLE IF NOT EXISTS memory_v2_fts USING fts5(content);
"""

#: #1437 F-06b：投影对账键上的部分唯一索引。键形状 = (tenant, user, content)——
#: **不带 target**：一条工具行可以同时服务 MEMORY.md 与 USER.md 里的同一段文本
#: （`project_entry` 的跨文件去重就是这个语义），带上 target 反而会放行两行。
#: 只约束工具来源的 active 行：服务来源行各有自己的 root/版本链，不该被这条键合并。
#:
#: 不放进 `_SCHEMA`：它引用 `projection_source`，旧库要等 `initialize()` 补完列才有
#: （审查 Corr N1——放 `_SCHEMA` 会让 `executescript` 在建列前抛 `no such column`，
#: 既有部署直接起不来）。同理必须容忍历史重复行（N1b）：P2-2 竞态存在期间建出的库
#: 可能已有两行同文本工具行，建索引会 `UNIQUE constraint failed`，升级即失败。
_TOOL_PROJECTION_INDEX = """
CREATE UNIQUE INDEX IF NOT EXISTS memory_v2_one_tool_projection
    ON memory_v2_records(content)
    WHERE status = 'active' AND projection_source = 'tool';
"""

#: 降级形态：同一个名字、同一组列，只是不带唯一性。单独拎出来是因为 `DROP` 之后
#: 任何失败路径都要能补回它（审查 Corr C5）。
_TOOL_PROJECTION_PLAIN_INDEX = """
CREATE INDEX IF NOT EXISTS memory_v2_one_tool_projection
    ON memory_v2_records(content)
    WHERE status = 'active' AND projection_source = 'tool';
"""

#: FTS5 的 `unicode61` 分词器把连续 CJK 当成**一个** token（实测 `用户喜欢冰美式咖啡` 是一个
#: token），于是"咖啡"永远匹配不到。索引侧按**单字**切 CJK、查询侧把词也切成单字短语，
#: 两边就对齐了：`"冰 美 式"` 命中 `冰美式` 且不乱序。英文仍按空白/标点分词，不受影响。
_CJK_RUN = re.compile(r"[\u3400-\u9fff\uf900-\ufaff]+")

_COLUMNS = (
    "memory_id, schema_version, root_id, version, kind, tier, content, payload, status, "
    "importance, strength, source_type, source_session_id, source_event_ids, evidence, "
    "valid_at, invalidated_at, superseded_by, created_at, updated_at, "
    "projection_source, projection_target"
)

#: #1437：`projection_target` 的合法取值。待投影账本表上有 CHECK，记录表没有——
#: 给记录表补 CHECK 要重建表（SQLite 不支持 ALTER ADD CONSTRAINT），代价远大于收益，
#: 所以在写入口做同一份校验（`create` / `enqueue_projection` / 带 target 的投影查询）。
_PROJECTION_TARGETS = frozenset({"memory", "user"})


def _require_projection_target(target: str | None) -> None:
    """`projection_target` 只允许两个文件名（服务来源行为 `None`）。"""
    if target is not None and target not in _PROJECTION_TARGETS:
        raise ValueError(f"unknown projection target {target!r}")


def _row_is_projection(row: aiosqlite.Row) -> bool:
    columns = row.keys()
    return row["projection_source"] == "tool" if "projection_source" in columns else False


def _row_target(row: aiosqlite.Row) -> str:
    """一条记录在 Markdown 里的落点（工具来源行以投影目标为准）。

    工具行的 `projection_target` 就是它当时写进的那个文件；服务来源行没有这个标记，
    按 `target_for(kind, tier)` 分拣。两者都缺（旧库未补列）时退回分拣，不会 KeyError。
    """
    keys = row.keys()
    target = row["projection_target"] if "projection_target" in keys else None
    if target in _PROJECTION_TARGETS:
        return str(target)
    return target_for(str(row["kind"]), str(row["tier"]))


def _fts_indexed(content: str) -> str:
    """索引侧文本：CJK 逐字切开，其余原样（见 `_CJK_RUN` 的说明）。"""
    return _CJK_RUN.sub(lambda match: " " + " ".join(match.group()) + " ", content)


def _fts_query(terms: Sequence[str]) -> str | None:
    """把关键词列表折成一条 FTS5 MATCH 表达式；没有可用词时返回 `None`。

    每个词都当**短语**（双引号包裹），所以用户词里的 `AND` / `*` / `-` 不会变成 FTS 语法。
    引号自身按 FTS5 规则双写。CJK 词切成单字短语，与索引侧的分词对齐。
    """
    clauses: list[str] = []
    for term in terms:
        if _CJK_RUN.search(term):
            phrase = " ".join(_CJK_RUN.sub(lambda m: " ".join(m.group()), term).split())
        else:
            phrase = term.replace('"', '""')
        if phrase:
            clauses.append(f'"{phrase}"')
    return " OR ".join(clauses) or None


class MemoryOperationV2(str, Enum):
    """outbox 里一条变更要求索引侧做什么。

    V2 **没有硬删记录行**的入口（删除/tombstone 属 MEM-V2-7），`delete` 指的是
    "把某个 memory_id 从派生索引里移除"——它由 supersede / invalidate 产生，
    因为这些状态不再允许出现在检索结果里（AC5）。
    """

    UPSERT = "upsert"
    DELETE = "delete"


@dataclass(frozen=True, slots=True)
class PendingMemoryChangeV2:
    """outbox 里的一条待同步变更，**自足**（删除变更没有"当前记录行"可依赖）。

    #1495：outbox 不再携带任何身份/作用域列。派生态只有 memory_id 与期望操作——
    那正是"当前事实"的全部坐标（内容在文件里，身份已不参与路由）。
    """

    operation: MemoryOperationV2
    memory_id: str
    revision: str
    record: MemoryRecordV2 | None = None

    def __post_init__(self) -> None:
        if self.operation is MemoryOperationV2.DELETE and self.record is not None:
            raise ValueError("delete change must not carry a record")
        if self.operation is MemoryOperationV2.UPSERT and self.record is None:
            raise ValueError("upsert change requires a record")


@dataclass(frozen=True, slots=True)
class DeletedMemoryV2:
    """One erased version: routing facts for the vector delete + what the markdown
    mirror needs to remove the entry.

    #1353 B-1：`tier` / `kind` / `content` 必须在这里——markdown 是权威层，删除后
    镜像要用**同一批**行做分拣与定位。放在 receipt 里而不是让 capability 删除前
    再读一次，是因为那次读与删除之间有窗口，且 bulk_delete 一次删多个 root。
    receipt 不序列化、不落日志（web 只读 `memory_id`），所以带上正文不改变任何
    对外契约。
    """

    memory_id: str
    kind: MemoryKind
    tier: MemoryTier
    content: str


@dataclass(frozen=True, slots=True)
class MemoryDeletionReceiptV2:
    """Content-free result for idempotent single or bulk deletion.

    ``content_hashes`` 只在 **tombstone-only** 分支填充：记录行早已不在，markdown 侧
    唯一还能对上的只剩条目正文的哈希（同样不含正文）。删除的正向路径仍走
    ``memories``——那里有原文，不需要哈希。
    """

    deleted: bool
    memories: tuple[DeletedMemoryV2, ...] = ()
    content_hashes: tuple[str, ...] = ()


async def _add_column_if_missing(
    connection, table: str, column: str, definition: str,
) -> None:
    """幂等补列（旧库迁移）：`definition` 是完整列定义（含类型与 DEFAULT）。

    `table` / `column` / `definition` 全部是本模块的字面量，不来自输入。
    """
    async with connection.execute(f"PRAGMA table_info({table})") as cursor:
        columns = {row["name"] for row in await cursor.fetchall()}
    if column not in columns:
        await connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


async def _ensure_tool_projection_index(connection) -> None:
    """建 `_TOOL_PROJECTION_INDEX`；撞上历史重复行就降级为普通索引（审查 Corr N1b）。

    重复行只可能来自 P2-2 竞态存在的那段时间，且它们本就是同一个逻辑事实——删掉
    后来的那条不丢信息（markdown 才是权威）。但**不在迁移里删数据**：升级路径不该
    悄悄丢行，降级 + 一条 warning 让人看得见。

    降级态的代价要说清（审查 Std R3-1 / Corr C4）：普通索引不带唯一性，并发写入的
    竞态会原样复现（实测 8 并发 ⇒ 8 行），代码层没有第二道闸——`project_entry` 是
    read-then-write，正是竞态本身。而且 `reproject` **清不掉**还在 markdown 里的重复行
    （它按摘要去重，三条同文本只会看见一条）；只有当这段文本从两个文件里都移除之后，
    每轮 `reproject` 才删掉一条，删空后的**下一次 `initialize`** 才会升级回唯一索引。
    """
    async with connection.execute("PRAGMA index_list(memory_v2_records)") as cursor:
        existing = {row["name"]: bool(row["unique"]) for row in await cursor.fetchall()}
    if existing.get("memory_v2_one_tool_projection") is True:
        return
    if "memory_v2_one_tool_projection" in existing:
        await connection.execute("DROP INDEX IF EXISTS memory_v2_one_tool_projection")
    try:
        await connection.executescript(_TOOL_PROJECTION_INDEX)
    except Exception as error:
        # DROP 已经执行过了：任何失败都先补回普通索引，否则这个库连查询索引都没有，
        # 比降级态更差（审查 Corr C5）。
        await connection.execute(_TOOL_PROJECTION_PLAIN_INDEX)
        if not isinstance(error, aiosqlite.IntegrityError):
            raise
        logger.warning(
            "memory_v2_one_tool_projection could not be created (duplicate tool rows from "
            "an older build); falling back to a non-unique index. Uniqueness is NOT enforced "
            "until the duplicates are gone: remove the duplicated text from both markdown "
            "files, then run `agent-harness memory reproject` once per duplicate (each pass "
            "deletes one row); "
            "the unique index is restored on the next start after the last one is gone.")


async def _table_columns(connection, table: str) -> set[str]:
    try:
        async with connection.execute(f"PRAGMA table_info({table})") as cursor:
            return {row["name"] for row in await cursor.fetchall()}
    except Exception:  # noqa: BLE001 — 表不存在时 PRAGMA 返回空集，个别驱动会抛。
        return set()


async def _migrate_derived_schema(connection) -> None:
    """把 #1495 之前的派生态表重建成无 (tenant, user, scope, project) 形状。

    只重建**可重建派生**的三张表（ADR-0056 §3.8）：records / outbox /
    projection_pending。操作状态（settings / tombstone / staged / blocked / jobs /
    receipt）从 #1494 起已在文件 owner 上，旧表既不读也不写。

    迁移是**保内容不保路由**：版本链、状态、provenance 原样搬过去，旧三元键丢弃
    （它们只在只读映射档案里作为来源标签，见 #1493）。`rebuildable` 的代价是
    outbox 可以整表重建（`enqueue_active_index_rebuild` 是它的正式入口），
    projection_pending 的未决行按内容保留，避免一次升级丢掉待收敛的账本。
    """
    legacy = {
        "memory_v2_records": (
            ("memory_id, schema_version, root_id, version, kind, tier, content, payload, "
             "status, importance, strength, source_type, source_session_id, "
             "source_event_ids, evidence, valid_at, invalidated_at, superseded_by, "
             "created_at, updated_at"),
            # projection_source/target 后加，旧库可能没有：缺失时用默认值。
            "projection_source, projection_target",
        ),
        "memory_v2_outbox": (("memory_id, revision, operation"), None),
        "memory_v2_projection_pending": (
            ("target, content_digest, content, session_id, event_id, attempts, "
             "last_error, updated_at"), None),
    }
    for table, (kept, optional) in legacy.items():
        columns = await _table_columns(connection, table)
        if not columns or not set(_LEGACY_ROUTING_COLUMNS).intersection(columns):
            continue
        selected = kept
        if optional and set(optional.split(", ")).issubset(columns):
            selected = f"{kept}, {optional}"
        # 记录表的 rowid 是 FTS 的外键（`memory_v2_fts.rowid = memory_v2_records.rowid`）。
        # 重建时**必须**原样搬 rowid：否则新表从 1 开始紧密编号，与旧 FTS 里带空洞的
        # rowid 错位，而 `initialize()` 的行数比对看不出这种错位（条数一样）⇒ 词法检索
        # 会命中别人的记录。
        source = f"rowid, {selected}" if table == "memory_v2_records" else selected
        target = f"(rowid, {selected})" if table == "memory_v2_records" else f"({selected})"
        await connection.execute("BEGIN IMMEDIATE")
        try:
            # RENAME 会把旧表自带的 `sqlite_autoindex_*` 一起改到临时名下（实测），
            # 所以同名索引不会撞车——**不要**去 DELETE sqlite_master（SQLite 直接拒绝）。
            await connection.execute(f"ALTER TABLE {table} RENAME TO {table}__routing_retired")
            # 建新表：直接复用 `_SCHEMA` 的 CREATE TABLE 语句。
            for statement in _SCHEMA.split(";"):
                if f"CREATE TABLE IF NOT EXISTS {table} " in statement:
                    await connection.execute(statement.strip())
                    break
            await connection.execute(
                f"INSERT INTO {table} {target} SELECT {source} "
                f"FROM {table}__routing_retired")
            await connection.execute(f"DROP TABLE {table}__routing_retired")
            await connection.commit()
        except Exception:
            await connection.rollback()
            raise
        logger.info("memory v2 derived table %s migrated off identity routing", table)


class SqliteMemoryV2Store:
    """V2 记录存储：SQLite 只保留可重建的派生态（records / outbox / FTS）。

    #1494 / ADR-0058 D6+D7：操作状态（settings / tombstone）已迁到
    ``<workspace>/memory-state/`` 的文件 owner。本类保留同名读方法作为 capability 的
    最小适配面——它们只是转给 `FileMemorySettingsStore` / `FileTombstoneStore`，
    不是第二份持久实现。
    """

    def __init__(
        self, database_path: str | Path, *, clock=None,
        state_root: MemoryStateRoot | None = None,
    ) -> None:
        self.database_path = Path(database_path)
        self._clock = clock or (lambda: datetime.now(UTC))
        self.state_root = state_root or MemoryStateRoot(
            self.database_path.parent / MEMORY_STATE_DIRECTORY_NAME)
        self._settings = FileMemorySettingsStore(self.state_root)
        self._tombstones = FileTombstoneStore(self.state_root)

    def _now(self) -> datetime:
        return self._clock().astimezone(UTC)

    async def initialize(self) -> None:
        self.database_path.parent.mkdir(parents=True, exist_ok=True)
        async with connect(self.database_path) as connection:
            await connection.execute("PRAGMA journal_mode=WAL")
            # #1495：先把旧库的派生态表搬成无路由形状，再建 `_SCHEMA`。
            # 顺序不能反：`executescript(_SCHEMA)` 里的 `CREATE TABLE IF NOT EXISTS`
            # 见到旧表会直接跳过，路由列就永远留在那里。
            await _migrate_derived_schema(connection)
            await connection.executescript(_SCHEMA)
            # #1437：工具写入的来源标记。旧行自动落 'service'——现存行确实都来自服务路径。
            await _add_column_if_missing(
                connection, "memory_v2_records", "projection_source",
                "TEXT NOT NULL DEFAULT 'service'")
            await _add_column_if_missing(
                connection, "memory_v2_records", "projection_target", "TEXT")
            await _ensure_tool_projection_index(connection)
            # #1353 §5：虚表与记录表行数一致 ⇒ 已同步，跳过全量重扫。
            # ponytail: 行数比对只能发现"少了/多了"（典型是 FTS 建表前就存在的旧库），
            # 发现不了"条数相同但内容被外部改过"；真需要就加一张 fts_version 表，
            # 等这种情形真的出现再说。
            # SELECT→DELETE→INSERT 必须是**一笔**写事务（#1353 审查 P2）：行数比对与
            # 取行若落在事务外，并发写者在两者之间插入的行会从索引里消失，而下一轮行数
            # 比对才勉强补回来。
            await connection.execute("BEGIN IMMEDIATE")
            rows = await (await connection.execute(
                "SELECT rowid, content FROM memory_v2_records")).fetchall()
            indexed = await (await connection.execute(
                "SELECT count(*) AS n FROM memory_v2_fts")).fetchone()
            if indexed is None or indexed["n"] != len(rows):
                await connection.execute("DELETE FROM memory_v2_fts")
                await connection.executemany(
                    "INSERT INTO memory_v2_fts(rowid, content) VALUES (?, ?)",
                    [(row["rowid"], _fts_indexed(row["content"])) for row in rows],
                )
            await connection.commit()

    # ----------------------------------------------------------------------------------
    # 写路径
    # ----------------------------------------------------------------------------------
    #
    # #376-1：这里的每个写方法都自开 `BEGIN IMMEDIATE`（直接，或经 `write_connection`），
    # 挂 `@retry_on_busy`（#515 模式，正本 `storage/sqlite.py`）。重试安全性：`BEGIN
    # IMMEDIATE` 是方法体内的第一条语句，写锁超时只可能发生在它、此时事务未提交，整块重跑
    # 等价于首次执行；拿到写锁后本连接独占写者，后续语句不会再撞 `database is locked`。
    #
    # 借用路径（`create` / `update` / `invalidate` 的 `connection=`）下装饰器是 no-op：
    # 借用者只在"调用方事务已持有写锁"时被传入（唯一借用方 `capability.*_in` 由
    # `jobs.commit_with_outcome` 的 `BEGIN IMMEDIATE` 之内调用）⇒ 同一条连接不可能再超时。
    # 该前提写在测试里（`tests/memory/v2/test_v2_write_retry.py`），不是新契约。

    @retry_on_busy
    async def create(
        self, draft: MemoryDraftV2, *,
        connection: aiosqlite.Connection | None = None,
        projection_source: str = "service", projection_target: str | None = None,
        memory_id: str | None = None,
    ) -> MemoryRecordV2:
        """新建一条逻辑记忆（version=1，root_id=自己的 id）。

        ``projection_source``/``projection_target`` 是**存储层内部**的来源标记（#1437）：
        只在 SQLite 列上存在，不进 `MemoryRecordV2` 契约。工具写入传
        ``projection_source="tool"`` + 目标文件名，服务写入用默认值。

        ``memory_id`` 是**调用方的幂等键**（#1494 AC4）：后台 apply / 审批重放把
        ``(operation, action index)`` 派生出的确定性 id 传进来，重跑时命中已有行就
        原样返回它——于是"记录已提交、job 终态未落"的窗口不会写出第二条逻辑记忆。
        """
        _require_projection_target(projection_target)
        return await self._insert(
            draft, root_id=None, version=1, previous=None, connection=connection,
            projection_source=projection_source, projection_target=projection_target,
            memory_id=memory_id)

    @retry_on_busy
    async def update(
        self, previous_id: str, draft: MemoryDraftV2, *,
        connection: aiosqlite.Connection | None = None,
        new_memory_id: str | None = None,
    ) -> MemoryRecordV2:
        """基于 `previous_id` 派生下一版：新 active 版本 + 旧版本置 superseded。

        版本号由**这里**决定（`previous.version + 1`），调用方给不了——R3 要求单调性
        是存储的保证，不是调用方的纪律。

        读与写**不共用**一个自开事务：并发写者各读到同一版 active，然后在 `_insert`
        的写事务里撞上 `memory_v2_one_active` 部分唯一索引。把"至多一条 active"交给
        数据库判定（而不是把读并进写事务去串行化全部写者）既贴合 R3 的原文——不变量在
        数据库层、不在调用方纪律——也不让一个更长的事务放大锁等待。
        借用路径下调用方的事务已经在跑，读自然落在里面（`connection` 透传）。
        """
        if new_memory_id is not None:
            replay = await self._existing_in(new_memory_id, connection)
            if replay is not None:
                return replay
        previous = await self._authorized_row(previous_id, connection=connection)
        self._require_active(previous, action="update")
        if (previous["source_type"] == SourceType.USER_EDIT.value
                and draft.source_type is SourceType.AUTOMATIC):
            raise PermissionError("automatic evidence cannot supersede a user-edited memory")
        return await self._insert(
            draft, root_id=previous["root_id"], version=previous["version"] + 1,
            previous=previous, connection=connection, memory_id=new_memory_id,
        )

    @retry_on_busy
    async def invalidate(
        self, memory_id: str, *,
        connection: aiosqlite.Connection | None = None,
    ) -> MemoryRecordV2:
        """把 active 记录置为 invalidated（内容保留，§5.4.2）。

        **幂等**（#1494）：已经 invalidated 的行原样返回，而不是抛
        "no longer active"。后台 apply / 审批重放可能重跑同一条撤回动作；
        把"已经撤回"当成失败会让整批重放降级，也违背"同 key 只一次逻辑更新"。
        """
        row = await self._authorized_row(memory_id, connection=connection)
        if row["status"] == MemoryStatus.INVALIDATED.value:
            return _to_record(row)
        self._require_active(row, action="invalidate")
        if row["source_type"] == SourceType.USER_EDIT.value:
            raise PermissionError("user-edited memory cannot be invalidated by automatic evidence")
        now = self._now().isoformat()
        async with write_connection(self.database_path, connection) as conn:
            cursor = await conn.execute(
                "UPDATE memory_v2_records SET status=?, invalidated_at=?, updated_at=? "
                "WHERE memory_id=? AND root_id=? AND version=? AND status=?",
                (MemoryStatus.INVALIDATED.value, now, now, memory_id, row["root_id"],
                 row["version"], MemoryStatus.ACTIVE.value))
            if cursor.rowcount != 1:
                raise ValueError("memory changed or is no longer active")
            await self._enqueue(conn, memory_id, MemoryOperationV2.DELETE)
            # 回读走**同一个**连接：借用进来的事务还没提交，另开一条连接在 WAL 下看不到
            # 本次改动，会读回旧状态（调用方据此发事件、报 action）。
            updated = await _row_in(conn, memory_id)
            if updated is None:  # pragma: no cover — 刚在同一个事务里 UPDATE 过
                raise KeyError(memory_id)
            return _to_record(updated)

    async def _insert(
        self, draft: MemoryDraftV2, *,
        root_id: str | None, version: int, previous: aiosqlite.Row | None,
        connection: aiosqlite.Connection | None = None,
        projection_source: str = "service", projection_target: str | None = None,
        memory_id: str | None = None,
    ) -> MemoryRecordV2:
        """插入一条新的 active 版本；`previous` 非空时同事务把它置为 superseded。"""
        memory_id = memory_id or str(uuid4())
        now = self._now().isoformat()
        record = MemoryRecordV2(
            **draft.model_dump(),
            id=memory_id,
            root_id=root_id or memory_id,
            version=version,
            status=MemoryStatus.ACTIVE,
            created_at=now,
            updated_at=now,
        )
        async with write_connection(self.database_path, connection) as conn:
            replay = await _row_in(conn, memory_id)
            if replay is not None:
                # 幂等键命中：这条逻辑写入已经成功过（上一次 apply 的终态没落成）。
                return _to_record(replay)
            if draft.source_type is SourceType.AUTOMATIC and await self._is_tombstoned_replay(
                draft,
            ):
                raise ValueError("automatic memory matches a deleted source")
            if previous is not None:
                # 更新必须仍命中最初读取的 active 版本；delete/update 可能在读写间提交。
                cursor = await conn.execute(
                    "UPDATE memory_v2_records SET status=?, superseded_by=?, updated_at=? "
                    "WHERE memory_id=? AND root_id=? AND version=? AND status=?",
                    (MemoryStatus.SUPERSEDED.value, memory_id, now, previous["memory_id"],
                     previous["root_id"], previous["version"], MemoryStatus.ACTIVE.value))
                if cursor.rowcount != 1:
                    raise ValueError("memory changed or is no longer active")
                await self._enqueue(conn, previous["memory_id"], MemoryOperationV2.DELETE)
            try:
                await conn.execute(
                    f"INSERT INTO memory_v2_records ({_COLUMNS}) VALUES "
                    "(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    self._values(record, projection_source, projection_target))
            except aiosqlite.IntegrityError as error:
                # 不在这里 rollback：自开事务时由 `write_connection` 收尾，借用事务时
                # 回滚是拥有者的事（见 `write_connection` 的说明）。
                raise ValueError(f"memory record conflicts with an existing row: {error}") from None
            # 词法腿同步（#1353 §5）：与记录行同一个事务，读到的永远是已提交的内容。
            await conn.execute(
                "INSERT INTO memory_v2_fts(rowid, content) "
                "SELECT rowid, ? FROM memory_v2_records WHERE memory_id=?",
                (_fts_indexed(record.content), memory_id))
            await self._enqueue(conn, memory_id, MemoryOperationV2.UPSERT)
        return record

    # ----------------------------------------------------------------------------------
    # 读路径
    # ----------------------------------------------------------------------------------

    async def get(self, memory_id: str) -> MemoryRecordV2:
        """按 id 取一条（含历史版本）；不存在 ⇒ `KeyError`。

        #1495：id 不再承载归属，读到一条历史记录不是越权——**当前事实**由文件决定，
        由 `MemoryV2Service.current_records` 负责过滤。本方法只回答"这条记录存在吗"。
        """
        async with connect(self.database_path) as connection:
            return await self._read_in(connection, memory_id)

    async def _existing_in(
        self, memory_id: str, connection: aiosqlite.Connection | None = None,
    ) -> MemoryRecordV2 | None:
        """幂等键回放：该 id 已存在 ⇒ 返回它，否则 None（#1494）。"""
        if connection is not None:
            row = await _row_in(connection, memory_id)
        else:
            async with connect(self.database_path) as own:
                row = await _row_in(own, memory_id)
        return None if row is None else _to_record(row)

    async def _read_in(
        self, connection: aiosqlite.Connection, memory_id: str,
    ) -> MemoryRecordV2:
        """在**给定**连接上读一条（`invalidate` 借事务回读自己的改动时用它）。"""
        row = await _row_in(connection, memory_id)
        if row is None:
            raise KeyError(memory_id)
        return _to_record(row)

    async def list_active(self, *, limit: int, offset: int = 0) -> list[MemoryRecordV2]:
        """列出全部 active 记录，新→旧。**调用方**负责再与当前文件条目求交。

        #1495：这里不再按任何归属谓词过滤。派生态的 active 行是"内容曾在此处"的
        历史痕迹；它是不是**当前事实**由 `MemoryV2Service.current_records` 对着两个
        内容文件判定。把过滤留在 store 会让"库里有、文件里没有"的旧行继续冒充当前。
        """
        async with (
            connect(self.database_path) as connection,
            connection.execute(
                "SELECT * FROM memory_v2_records WHERE status='active' "
                "ORDER BY created_at DESC, memory_id DESC LIMIT ? OFFSET ?",
                (max(0, limit), max(0, offset))) as cursor,
        ):
            return [_to_record(row) for row in await cursor.fetchall()]

    async def keyword_search(
        self, terms: Sequence[str], *, limit: int, memory_ids: Sequence[str] | None = None,
    ) -> list[MemoryRecordV2]:
        """词法检索腿：FTS5 命中 → 回记录表复核 active（#1353 §5）。

        #1495：不再有身份 / scope 谓词。`memory_ids` 是调用方给的**当前事实**集合
        （来自 `MemoryV2Service.current_records`，即文件条目与 active 行的交集）；
        `None` 表示不过滤（纯 SQLite 部署 / 历史查询）。检索腿只回答"哪些 active 行
        匹配这些词"，"它是不是当前事实"由调用方求交——两者职责不混。
        """
        safe_terms = list(dict.fromkeys(term for term in terms if term))[:64]
        if not safe_terms or limit <= 0:
            return []
        match = _fts_query(safe_terms)
        if match is None:
            return []
        params: list[object] = [match]
        clauses = ["status='active'", "tier='collection'"]
        if memory_ids is not None:
            ids = list(dict.fromkeys(memory_ids))
            if not ids:
                return []
            clauses.append(f"memory_id IN ({','.join('?' * len(ids))})")
            params.extend(ids)
        params.append(max(0, min(limit, 128)))
        async with (
            connect(self.database_path) as connection,
            connection.execute(f"""
                SELECT * FROM memory_v2_records
                WHERE rowid IN (SELECT rowid FROM memory_v2_fts WHERE memory_v2_fts MATCH ?)
                  AND {' AND '.join(clauses)}
                ORDER BY updated_at DESC, memory_id LIMIT ?
            """, params) as cursor,
        ):
            return [_to_record(row) for row in await cursor.fetchall()]

    async def list_profiles(self, *, limit: int = 256) -> list[MemoryRecordV2]:
        """Read the bounded, active semantic profile candidate set."""
        async with (
            connect(self.database_path) as connection,
            connection.execute("""
                SELECT * FROM memory_v2_records
                WHERE tier='profile' AND kind='semantic' AND status='active'
                ORDER BY importance DESC, strength DESC, updated_at DESC, memory_id
                LIMIT ?
            """, (max(0, min(limit, 256)),)) as cursor,
        ):
            return [_to_record(row) for row in await cursor.fetchall()]

    async def active_records(self) -> list[MemoryRecordV2]:
        """全部 active 记录（不分页）——当前读面的候选集，由 service 与文件求交。"""
        async with (
            connect(self.database_path) as connection,
            connection.execute(
                "SELECT * FROM memory_v2_records WHERE status='active' "
                "ORDER BY created_at DESC, memory_id DESC") as cursor,
        ):
            return [_to_record(row) for row in await cursor.fetchall()]

    async def list_records(
        self, *, query: str | None = None, kind: MemoryKind | None = None,
        status: MemoryStatus | None = None, memory_ids: Sequence[str] | None = None,
        limit: int = 50, offset: int = 0,
    ) -> list[MemoryRecordV2]:
        """List non-deleted versions using the governance API filters.

        ``memory_ids`` 是调用方给的**当前事实**集合（来自文件条目）；`None` 表示
        "不过滤"（历史查询与纯 SQLite 部署）。身份与 scope 过滤已随 #1495 退役。
        """
        clauses = ["1=1"]
        values: list[object] = []
        if memory_ids is not None:
            ids = list(dict.fromkeys(memory_ids))
            if not ids:
                return []
            clauses.append(f"memory_id IN ({','.join('?' * len(ids))})")
            values.extend(ids)
        if kind is not None:
            clauses.append("kind=?")
            values.append(kind.value)
        if status is not None:
            clauses.append("status=?")
            values.append(status.value)
        if query:
            clauses.append(
                "(instr(lower(content), lower(?)) > 0 "
                "OR instr(lower(payload), lower(?)) > 0)"
            )
            values.extend((query, query))
        values.extend((max(0, limit), max(0, offset)))
        async with (
            connect(self.database_path) as connection,
            connection.execute(
                f"SELECT * FROM memory_v2_records WHERE {' AND '.join(clauses)} "
                "ORDER BY created_at DESC, memory_id DESC LIMIT ? OFFSET ?", values,
            ) as cursor,
        ):
            return [_to_record(row) for row in await cursor.fetchall()]

    async def list_tombstones(
        self, *, query: str | None = None, limit: int = 50, offset: int = 0,
    ) -> list[MemoryTombstoneV2]:
        """List only unexpired tombstone identifiers and deletion times."""
        return await self._tombstones.list_for_async(
            query=query, limit=limit, offset=offset, now=self._now(),
        )

    async def get_tombstone(self, memory_id: str) -> MemoryTombstoneV2:
        """Read one unexpired tombstone without exposing hashes or deletion reason."""
        payload = await self._tombstones.get_raw_async(memory_id)
        now_stamp = self._now().isoformat()
        if payload is None or not self._tombstones.visible_payload(
            payload, now_stamp=now_stamp,
        ):
            raise KeyError(memory_id)
        return self._tombstones.to_view(payload)

    async def list_tombstone_versions(self, root_id: str) -> list[MemoryTombstoneV2]:
        """List the content-free deletion markers for one logical memory."""
        return await self._tombstones.versions_async(root_id)

    @retry_on_busy
    async def active_contents_by_target_excluding(
        self, *, exclude_ids: set[str],
    ) -> dict[str, set[str]]:
        """仍被**其它 active 记录**引用的正文，按 Markdown 目标分组。

        Markdown 对同一 target 内的同一正文只有一条；两个 root 恰好同正文时，删其中一个
        不能把另一个的唯一副本清掉。但跨 target 的同正文各自独立存在——把全局正文集合
        当成共享会让 MEMORY.md 的真删除被 USER.md 的副本挡掉（review P2-2）。这里按
        落点分组返回，由调用方只在**同一文件**内判共享。

        #1495：落点不再是 `target_for(kind, tier)` 一句——文件独有的条目是由
        `current_records` 补出来的派生行，`draft_for` 给它的 kind/tier 只能选一个
        （semantic/collection ⇒ MEMORY.md），而它实际在 USER.md 里。所以工具来源行
        以 `projection_target`（#1437 就有的存储层来源标记）为准，见 `_row_target`。
        """
        async with (
            connect(self.database_path) as connection,
            connection.execute(
                "SELECT memory_id, content, kind, tier, "
                "projection_source, projection_target FROM memory_v2_records "
                "WHERE status='active'",
            ) as cursor,
        ):
            rows = await cursor.fetchall()
        grouped: dict[str, set[str]] = {"memory": set(), "user": set()}
        for row in rows:
            if str(row["memory_id"]) in exclude_ids:
                continue
            target = _row_target(row)
            grouped.setdefault(target, set()).add(str(row["content"]))
        return grouped

    async def markdown_targets(
        self, memory_ids: Sequence[str],
    ) -> dict[str, tuple[str, bool]]:
        """每条记录落在哪个 Markdown 文件，以及它是否是投影行。

        删除 / 编辑要改的是**条目实际所在**的那个文件。只按 `target_for(kind, tier)`
        推会改错文件：文件独有的 USER.md 条目在派生层是 semantic/collection，按 kind/
        tier 会算成 MEMORY.md，于是删一条 USER 条目却去 MEMORY.md 里找（#1495 AC1
        的治理面就是这么漏的）。

        第二个返回值说明这条是不是 `projection_source='tool'` 的投影行——投影行的
        kind/tier 是 `draft_for` 编出来的、不代表用户意图，更新时必须待在原文件里；
        服务行（formation / 工具写入）则按新 draft 的 kind/tier 分拣。
        """
        wanted = [memory_id for memory_id in dict.fromkeys(memory_ids) if memory_id]
        if not wanted:
            return {}
        async with (
            connect(self.database_path) as connection,
            connection.execute(
                "SELECT memory_id, kind, tier, projection_source, projection_target "
                f"FROM memory_v2_records WHERE memory_id IN ({','.join('?' * len(wanted))})",
                wanted) as cursor,
        ):
            rows = await cursor.fetchall()
        return {
            str(row["memory_id"]): (_row_target(row), _row_is_projection(row))
            for row in rows
        }

    @retry_on_busy
    async def prepare_tombstones(
        self, *, memory_id: str | None = None, kind: MemoryKind | None = None,
        memory_ids: Sequence[str] | None = None, reason: str = "user_request",
    ) -> tuple[DeletedMemoryV2, ...]:
        """先落墓碑并返回待删记录（#1494 / ADR-0058 D7+D8）。

        删除的顺序是 **墓碑 → 内容 → records**：调用方拿到本方法的返回值后先让
        `MemoryCommit` 清 markdown，成功后才调用 `delete/bulk_delete` 删记录。
        墓碑先于内容落盘，所以即使进程在中间被杀，旧输入也已不能重放。
        """
        async with connect(self.database_path) as connection:
            if memory_id is not None:
                row = await _row_in(connection, memory_id)
                if row is None:
                    return ()
                root_ids = [str(row["root_id"])]
            else:
                clauses = ["status='active'"]
                values: list[object] = []
                if memory_ids is not None:
                    ids = list(dict.fromkeys(memory_ids))
                    if not ids:
                        return ()
                    clauses.append(f"memory_id IN ({','.join('?' * len(ids))})")
                    values.extend(ids)
                if kind is not None:
                    clauses.append("kind=?")
                    values.append(kind.value)
                async with connection.execute(
                    "SELECT DISTINCT root_id FROM memory_v2_records WHERE "
                    + " AND ".join(clauses) + " ORDER BY root_id", values,
                ) as cursor:
                    root_ids = [str(row["root_id"]) for row in await cursor.fetchall()]
            rows: list[Any] = []
            for root_id in root_ids:
                rows.extend(await self._root_rows(connection, root_id))
            if rows:
                await self._tombstones.record_async(
                    [TombstoneDraft.from_record(item) for item in rows],
                    reason=reason, now=self._now(),
                )
            return tuple(_deleted_from_row(item) for item in rows)

    @retry_on_busy
    async def delete(
        self, memory_id: str, *, reason: str = "user_request",
    ) -> MemoryDeletionReceiptV2:
        """Erase every version of a logical memory and retain only 30-day hashes."""
        async with connect(self.database_path) as connection:
            await connection.execute("BEGIN IMMEDIATE")
            row = await _row_in(connection, memory_id)
            if row is None:
                visible = self._tombstones.visible(memory_id, now=self._now())
                if visible is None:
                    await connection.rollback()
                    raise KeyError(memory_id)
                await connection.commit()
                # #1353 审查 P3：记录行早已不在时，markdown 侧唯一还能对上的线索是
                # 墓碑里的正文哈希（全版本）。不回传它，残留条目没有任何清理入口。
                return MemoryDeletionReceiptV2(
                    deleted=False,
                    content_hashes=tuple(visible.get("content_hashes") or ()),
                )
            receipt = await self._delete_root_in(
                connection, row["root_id"], reason=reason, now=self._now(),
            )
            await connection.commit()
        return receipt

    @retry_on_busy
    async def bulk_delete(
        self, *, kind: MemoryKind | None, memory_ids: Sequence[str] | None = None,
    ) -> list[MemoryDeletionReceiptV2]:
        """Atomically erase logical records, optionally restricted by kind / current set.

        **不按 status 收窄**：`status='active'` 是调用方（`MemoryV2Service.bulk_delete`
        用 `current_records()` 求出的当前集）的判定，不是存储的判定。存储层在这里越权
        加一条 active 谓词会静默漏掉已失效 root 的删除——那正是本方法原子性要覆盖的场景。
        """
        async with connect(self.database_path) as connection:
            await connection.execute("BEGIN IMMEDIATE")
            clauses: list[str] = []
            values: list[object] = []
            if memory_ids is not None:
                ids = list(dict.fromkeys(memory_ids))
                if not ids:
                    await connection.rollback()
                    return []
                clauses.append(f"memory_id IN ({','.join('?' * len(ids))})")
                values.extend(ids)
            if kind is not None:
                clauses.append("kind=?")
                values.append(kind.value)
            where = " AND ".join(clauses) if clauses else "1=1"
            async with connection.execute(
                f"SELECT DISTINCT root_id FROM memory_v2_records WHERE {where} "
                "ORDER BY root_id", values,
            ) as cursor:
                roots = [row["root_id"] for row in await cursor.fetchall()]
            now = self._now()
            receipts = [
                await self._delete_root_in(
                    connection, root_id, reason="bulk_delete", now=now,
                )
                for root_id in roots
            ]
            await connection.commit()
        return receipts

    async def _delete_root_in(
        self, connection: aiosqlite.Connection, root_id: str,
        *, reason: str, now: datetime,
    ) -> MemoryDeletionReceiptV2:
        rows = await self._root_rows(connection, root_id)
        # 墓碑先于记录删除落盘（ADR-0058 D7）：崩溃在它之后，旧输入已经不能重放。
        # 这是几个小 JSON 的原子替换，随调用方事务一起完成；跨载体不原子，由删除
        # 重入 + 墓碑（`del_` 回执对内容）收敛。
        if rows:
            await self._tombstones.record_async(
                [TombstoneDraft.from_record(item) for item in rows],
                reason=reason, now=now,
            )
        deleted: list[DeletedMemoryV2] = []
        for item in rows:
            deleted.append(_deleted_from_row(item))
            await self._enqueue(connection, item["memory_id"], MemoryOperationV2.DELETE)

        await connection.execute(
            "DELETE FROM memory_v2_fts WHERE rowid IN "
            "(SELECT rowid FROM memory_v2_records WHERE root_id=?)", (root_id,))
        await connection.execute("DELETE FROM memory_v2_records WHERE root_id=?", (root_id,))
        return MemoryDeletionReceiptV2(deleted=bool(deleted), memories=tuple(deleted))

    async def get_settings(self) -> MemorySettingsV2:
        """四开关由文件 owner 承载（`memory-state/settings.json`，ADR-0058 D6）。

        #1495：连形式上的身份形参也去掉——本机设置从来就没有身份路由（裁决 7），
        留着形参只会让人以为还能按身份分片。
        """
        return await self._settings.get()

    async def update_settings(
        self, *, extraction_enabled: bool | None = None, recall_enabled: bool | None = None,
        fallback_enabled: bool | None = None, write_approval: bool | None = None,
    ) -> MemorySettingsV2:
        return await self._settings.update(
            extraction_enabled=extraction_enabled, recall_enabled=recall_enabled,
            fallback_enabled=fallback_enabled, write_approval=write_approval,
        )

    async def purge_expired_tombstones(self, *, now: datetime | None = None) -> int:
        """Purge tombstone files after the 30-day retention; ``now`` is injectable."""
        return await self._tombstones.purge_expired_async(now=now or self._now())

    # ----------------------------------------------------------------------------------
    # 投影对账（#1437 F-06 / F-06b）
    # ----------------------------------------------------------------------------------
    #
    # 来源过滤按用途分：`tool_projection_digests` 写死 `projection_source='tool'`（对账
    # 只认工具行，服务行永不参与），`find_active_by_digest` 则**不过滤来源**——投影去重
    # 要把同文本的服务行也算进来（审查 Corr N2）。前者可按 target 收窄，后者**刻意不按
    # target 过滤**（一条工具行可同时服务两个文件）。正文摘要仍在 Python 侧比对：
    # `entry_digest` 是 sha256，SQLite 没有内置函数，
    # 想下推就得另存一列摘要。当前规模（单用户数百条）下这几次扫描是常数级开销，
    # 不值得为此加列 + 回填迁移；真到万级再按 `ponytail` 的口径加 `content_digest`
    # 列与索引（与 `memory_v2_one_tool_projection` 合并建设）。

    @staticmethod
    def _require_projection_target(target: str) -> str:
        """`projection_target` 只允许两个文件名（代码层校验，理由见常量注释）。"""
        _require_projection_target(target)
        return target

    async def tool_projection_digests(self, target: str | None = None) -> dict[str, str]:
        """active 工具来源行的 ``{正文摘要: 正文}``；``target`` 省略即不分文件。

        `reproject_target` 用它算「派生层已有 vs markdown 现有」的差集；扫描条件写死
        `projection_source='tool'`，所以服务来源行永远不在结果里（非干扰论证第 1 条）。
        带正文是为了让删除侧能直接复用撤回逻辑（它按 content 定位），不必再查一次。

        对账必须**不分 target**：一条工具行可以同时服务两个文件（去重键不带 target），
        按 target 取会让共享行在对不上的那一侧变成看不见的孤儿（审查 Corr N5）。
        """
        sql = ("SELECT content FROM memory_v2_records "
               "WHERE projection_source='tool' AND status='active'")
        params: list[object] = []
        if target is not None:
            self._require_projection_target(target)
            sql += " AND projection_target=?"
            params.append(target)
        async with (
            connect(self.database_path) as connection,
            connection.execute(sql, params) as cursor,
        ):
            return {self._digest(row["content"]): row["content"]
                    for row in await cursor.fetchall()}

    async def find_active_by_digest(
        self, digest: str, *, tier: MemoryTier | None = None,
    ) -> MemoryRecordV2 | None:
        """按正文摘要找一条 active 行，用于「这条要不要再投影」的去重判定。

        唯一调用方是 `project_entry`：去重域是「**目标可见范围内**的任何来源」（设计
        §5.3 第 2 条，审查 Corr N2）——服务行本身就是这句话的派生态，再建工具行会让
        检索命中两次。撤回不走这里，`_retract` 用 `find_tool_by_digest`（只认工具来源，
        服务行不得被撤回删掉）。

        ``tier`` 仍是**可见性**参数：`profile` 行不该挡 `collection`（审查 Corr C1——
        当前读面只把 collection 当检索候选，抑制了就等于这条文本在派生层彻底检索不到）。
        #1495 起 scope/project 谓词随路由一起退役。

        不按 target 过滤：一条工具行可以同时服务两个文件（见 `project_entry` 的
        跨文件去重语义与 `memory_v2_one_tool_projection` 的键形状）。
        """
        sql = "SELECT * FROM memory_v2_records WHERE status='active'"
        params: list[object] = []
        if tier is not None:
            sql += " AND tier=?"
            params.append(tier.value)
        async with (
            connect(self.database_path) as connection,
            connection.execute(sql, params) as cursor,
        ):
            rows = await cursor.fetchall()
        for row in rows:
            if self._digest(row["content"]) == digest:
                return _to_record(row)
        return None

    async def find_tool_by_digest(self, digest: str) -> MemoryRecordV2 | None:
        """按正文摘要找一条 active **工具来源**行（任一 target）——撤回用。

        服务来源行即使内容相同也不返回：删它会连带删掉一条独立的逻辑记忆。
        """
        async with (
            connect(self.database_path) as connection,
            connection.execute(
                "SELECT * FROM memory_v2_records "
                "WHERE projection_source='tool' AND status='active'",
            ) as cursor,
        ):
            rows = await cursor.fetchall()
        for row in rows:
            if self._digest(row["content"]) == digest:
                return _to_record(row)
        return None

    @retry_on_busy
    async def enqueue_projection(
        self, target: str, content: str, *,
        session_id: str | None = None, event_id: str | None = None,
    ) -> None:
        """写一行待投影账本（`ON CONFLICT DO UPDATE`：保留已有 `attempts`/`last_error`）。"""
        self._require_projection_target(target)
        async with connect(self.database_path) as connection:
            await connection.execute("BEGIN IMMEDIATE")
            await connection.execute(
                "INSERT INTO memory_v2_projection_pending "
                "(target, content_digest, content, session_id, event_id, "
                "attempts, last_error, updated_at) "
                "VALUES (?, ?, ?, ?, ?, 0, NULL, ?) "
                "ON CONFLICT(target, content_digest) DO UPDATE SET "
                "content=excluded.content, session_id=excluded.session_id, "
                "event_id=excluded.event_id, updated_at=excluded.updated_at",
                (target, self._digest(content), content,
                 session_id, event_id, self._now().isoformat()),
            )
            await connection.commit()

    async def pending_projections(self) -> list[dict[str, object]]:
        async with (
            connect(self.database_path) as connection,
            connection.execute(
                "SELECT target, content_digest, content, session_id, event_id, attempts "
                "FROM memory_v2_projection_pending "
                "ORDER BY updated_at, target, content_digest",
            ) as cursor,
        ):
            return [dict(row) for row in await cursor.fetchall()]

    @retry_on_busy
    async def clear_projection(self, target: str, digest: str) -> None:
        async with connect(self.database_path) as connection:
            await connection.execute("BEGIN IMMEDIATE")
            await connection.execute(
                "DELETE FROM memory_v2_projection_pending "
                "WHERE target=? AND content_digest=?",
                (target, digest),
            )
            await connection.commit()

    @retry_on_busy
    async def record_projection_failure(
        self, target: str, digest: str, error_type: str,
    ) -> None:
        """失败留痕：只记**异常类型名**，不记内容（与 `memory_tool` 的告警同口径）。"""
        async with connect(self.database_path) as connection:
            await connection.execute("BEGIN IMMEDIATE")
            await connection.execute(
                "UPDATE memory_v2_projection_pending "
                "SET attempts=attempts+1, last_error=?, updated_at=? "
                "WHERE target=? AND content_digest=?",
                (error_type, self._now().isoformat(), target, digest),
            )
            await connection.commit()

    async def _root_rows(
        self, connection: aiosqlite.Connection, root_id: str,
    ) -> list[aiosqlite.Row]:
        async with connection.execute(
            "SELECT * FROM memory_v2_records WHERE root_id=? ORDER BY version", (root_id,),
        ) as cursor:
            return list(await cursor.fetchall())

    async def _is_tombstoned_replay(self, draft: MemoryDraftV2) -> bool:
        """删除抑制：正文或任一来源事件命中未过期墓碑 ⇒ 拒绝重放（ADR-0056 §3.5）。

        判据逐字保留旧 SQL 版本，载体换成墓碑文件（同步小文件扫描；保留期 30 天
        把规模钳在常数级）。
        """
        return await asyncio.to_thread(
            self._tombstones.blocks_replay,
            content=draft.content, source_event_ids=draft.source_event_ids, now=self._now(),
        )

    @staticmethod
    def _digest(value: str) -> str:
        return entry_digest(value)

    async def list_versions(self, root_id: str) -> list[MemoryRecordV2]:
        """一个逻辑记忆的全部版本，新→旧（§6.4 的版本历史；不含被删除的内容）。"""
        async with (
            connect(self.database_path) as connection,
            connection.execute(
                "SELECT * FROM memory_v2_records WHERE root_id=? ORDER BY version DESC", (root_id,)
            ) as cursor,
        ):
            rows = await cursor.fetchall()
        if not rows:
            raise KeyError(root_id)
        return [_to_record(row) for row in rows]

    # ----------------------------------------------------------------------------------
    # outbox（relay 专用，不暴露给模型/请求）
    # ----------------------------------------------------------------------------------

    @retry_on_busy
    async def enqueue_active_index_rebuild(self, *, page_size: int = 500) -> int:
        """Requeue every authoritative active row for an operator-led index rebuild.

        This is intentionally not part of the user-facing capability. It atomically records
        the current desired state in the durable outbox. The caller must hold the workspace
        instance lock while the derived index is rebuilt.
        """
        if page_size <= 0:
            raise ValueError("page_size must be positive")
        count = 0
        after_id = ""
        async with write_connection(self.database_path) as connection:
            while True:
                async with connection.execute(
                    "SELECT memory_id FROM memory_v2_records "
                    "WHERE status=? AND memory_id>? ORDER BY memory_id LIMIT ?",
                    (MemoryStatus.ACTIVE.value, after_id, page_size),
                ) as cursor:
                    rows = await cursor.fetchall()
                if not rows:
                    break
                for row in rows:
                    await self._enqueue(
                        connection, row["memory_id"], MemoryOperationV2.UPSERT)
                count += len(rows)
                after_id = rows[-1]["memory_id"]
        return count

    async def pending(self, limit: int = 100, after_id: str = "") -> list[PendingMemoryChangeV2]:
        """relay 的读取入口：以 **outbox 为驱动表**（LEFT JOIN 记录行）。

        #1495：outbox 只剩 (memory_id, revision, operation)；JOIN 只用来取"要索引的内容"。
        """
        async with (
            connect(self.database_path) as connection,
            connection.execute("""
                SELECT o.memory_id AS memory_id, o.revision AS revision, o.operation AS operation,
                       r.schema_version AS schema_version, r.root_id AS root_id, r.version AS version,
                       r.kind AS kind, r.tier AS tier, r.content AS content, r.payload AS payload,
                       r.status AS status, r.importance AS importance, r.strength AS strength,
                       r.source_type AS source_type, r.source_session_id AS source_session_id,
                       r.source_event_ids AS source_event_ids, r.evidence AS evidence,
                       r.valid_at AS valid_at, r.invalidated_at AS invalidated_at,
                       r.superseded_by AS superseded_by, r.created_at AS created_at,
                       r.updated_at AS updated_at
                FROM memory_v2_outbox o LEFT JOIN memory_v2_records r ON r.memory_id = o.memory_id
                WHERE o.memory_id > ? ORDER BY o.memory_id LIMIT ?
            """, (after_id, max(0, limit))) as cursor,
        ):
            rows = await cursor.fetchall()
        return [self._change(row) for row in rows]

    @retry_on_busy
    async def acknowledge(self, change: PendingMemoryChangeV2) -> bool:
        """按 `revision` 原子确认一条变更已收敛；匹配到才返回 `True`（重放第二次即 `False`）。

        **outbox 行自身就是"还没收敛"的标记**：删掉它 = 收敛完成。这里刻意不在记录行上
        再写一个"已索引"列——那个标记没有任何读者，而多一份状态就多一处可能与 outbox 不一致。
        """
        async with connect(self.database_path) as connection:
            await connection.execute("BEGIN IMMEDIATE")
            cursor = await connection.execute(
                "DELETE FROM memory_v2_outbox WHERE memory_id=? AND revision=?",
                (change.memory_id, change.revision))
            matched = cursor.rowcount == 1
            await connection.commit()
        return matched

    @staticmethod
    async def _enqueue(connection, memory_id: str, operation: MemoryOperationV2) -> None:
        """outbox 每个 memory_id 一行：表达"该 id 的索引期望状态"。

        同 id 后来的写覆盖前一版本（含 upsert↔delete 互相覆盖）——索引只需收敛到
        最新期望；`revision` 变化同时是 relay 重试预算的重置信号。
        """
        await connection.execute("""
            INSERT INTO memory_v2_outbox (memory_id, revision, operation)
            VALUES (?, ?, ?)
            ON CONFLICT(memory_id) DO UPDATE SET revision=excluded.revision,
                operation=excluded.operation
        """, (memory_id, str(uuid4()), operation.value))

    @staticmethod
    def _change(row: aiosqlite.Row) -> PendingMemoryChangeV2:
        operation = MemoryOperationV2(row["operation"])
        record = _to_record(row) if operation is MemoryOperationV2.UPSERT and row["status"] is not None else None
        if operation is MemoryOperationV2.UPSERT and record is None:
            # 记录行已经不在（不可能来自本模块的路径，但磁盘上的状态不保证合法）：
            # 期望状态按"索引里不该有这条"处理，否则索引会停在一个无人认领的向量上。
            logger.warning("Memory V2 outbox entry %s has no record row; treating as delete",
                           row["memory_id"])
            operation = MemoryOperationV2.DELETE
        return PendingMemoryChangeV2(
            operation=operation, memory_id=row["memory_id"],
            revision=str(row["revision"]), record=record)

    # ----------------------------------------------------------------------------------
    # 存在性
    # ----------------------------------------------------------------------------------
    #
    # #1495：这里原来叫"授权"，按 (tenant, user, project) 判一条记录能不能被看见。
    # 记忆归属回到"本机唯一内容文件"之后，按身份切分已无意义（裁决 7：不换名
    # `owner_id` 复制三元路由）。**鉴权仍在入口**：`commands.trusted_identity_for_session`
    # 的 `"user" in scopes` 检查、web 的 403、Runtime permission 都一字未动。
    # 本方法只剩"这一行存在吗"。

    async def _authorized_row(
        self, memory_id: str, *,
        connection: aiosqlite.Connection | None = None,
    ) -> aiosqlite.Row:
        """取一条；给了 `connection` 就在**借来的事务**里读（`update` 用它）。"""
        if connection is not None:
            row = await _row_in(connection, memory_id)
        else:
            async with connect(self.database_path) as owned:
                row = await _row_in(owned, memory_id)
        if row is None:
            raise KeyError(memory_id)
        return row

    @staticmethod
    def _require_active(row: aiosqlite.Row, *, action: str) -> None:
        if row["status"] != MemoryStatus.ACTIVE.value:
            raise ValueError(f"cannot {action} a {row['status']} memory record")

    @staticmethod
    def _values(
        record: MemoryRecordV2, projection_source: str = "service",
        projection_target: str | None = None,
    ) -> tuple:
        return (
            record.id, record.schema_version, record.root_id, record.version,
            record.kind.value, record.tier.value,
            record.content, record.payload.model_dump_json(), record.status.value,
            record.importance, record.strength, record.source_type.value,
            record.source_session_id, json.dumps(record.source_event_ids, ensure_ascii=False),
            json.dumps([item.model_dump() for item in record.evidence], ensure_ascii=False),
            record.valid_at, record.invalidated_at, record.superseded_by,
            record.created_at, record.updated_at,
            projection_source, projection_target,
        )


async def _row_in(connection: aiosqlite.Connection, memory_id: str) -> aiosqlite.Row | None:
    """按 id 读一行；读不到返回 `None`——授权判定是调用方的事，不是这一行的事。"""
    async with connection.execute(
        "SELECT * FROM memory_v2_records WHERE memory_id=?", (memory_id,)
    ) as cursor:
        return await cursor.fetchone()


def _deleted_from_row(row: aiosqlite.Row) -> DeletedMemoryV2:
    return DeletedMemoryV2(
        memory_id=row["memory_id"], kind=MemoryKind(row["kind"]),
        tier=MemoryTier(row["tier"]), content=row["content"],
    )


def _to_record(row: aiosqlite.Row) -> MemoryRecordV2:
    return MemoryRecordV2(
        id=row["memory_id"],
        schema_version=row["schema_version"],
        root_id=row["root_id"],
        version=row["version"],
        kind=MemoryKind(row["kind"]),
        tier=MemoryTier(row["tier"]),
        content=row["content"],
        payload=json.loads(row["payload"]),
        status=MemoryStatus(row["status"]),
        importance=row["importance"],
        strength=row["strength"],
        source_type=SourceType(row["source_type"]),
        source_session_id=row["source_session_id"],
        source_event_ids=json.loads(row["source_event_ids"]),
        evidence=[EvidenceItem(**item) for item in json.loads(row["evidence"])],
        valid_at=row["valid_at"],
        invalidated_at=row["invalidated_at"],
        superseded_by=row["superseded_by"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _to_tombstone(row: aiosqlite.Row) -> MemoryTombstoneV2:
    return MemoryTombstoneV2(
        id=row["memory_id"],
        root_id=row["root_id"],
        deleted_at=row["deleted_at"],
    )
