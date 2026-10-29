"""领域异常 → HTTP 映射的单一 source of truth（ARCH-5，#144）。

此前这段映射在 11 个 handler（app.py 10 + lineage.py 1）里各自重述，共 37 个
except 臂。本测试把「审计结论」钉成契约：状态码只允许在
`web/domain_errors.py::_DOMAIN_ERROR_STATUS` 一处改动。
"""

from __future__ import annotations

import errno
import sqlite3

import pytest

from agent_harness.memory.errors import MemoryDomainError, MemoryNotFound
from agent_harness.memory.v2.capability import MemoryContentRejected
from agent_harness.session.errors import SessionNotFound, SessionServiceError
from agent_harness.storage.sqlite import StorageBusyError
from agent_harness.web.domain_errors import (
    _DOMAIN_ERROR_STATUS,
    _MEMORY_ERROR_STATUS,
    _STORAGE_ERROR_STATUS,
    _WORKSPACE_ERROR_STATUS,
    http_error,
    memory_http_error,
    storage_http_error,
    storage_http_status,
    workspace_http_error,
)
from agent_harness.workspace import (
    UnknownLedgerEntry,
    WorkspaceError,
)


def _all_subclasses(cls: type) -> set[type]:
    out: set[type] = set()
    for sub in cls.__subclasses__():
        out.add(sub)
        out |= _all_subclasses(sub)
    return out


def test_status_map_covers_every_domain_exception():
    """新增领域异常必须显式登记状态码。

    这是本设计的**正确性前提**：`http_error` 用直接索引查表（不猜、不回退），
    所以漏登记的类型一旦被端点捕获就会 KeyError。宁可在这里先红。
    """
    missing = _all_subclasses(SessionServiceError) - set(_DOMAIN_ERROR_STATUS)
    assert not missing, (
        "以下领域异常未登记 HTTP 状态码："
        f"{sorted(c.__name__ for c in missing)}"
    )


def test_status_map_is_the_audited_contract():
    """ARCH-5 逐 handler 审计结论（11 handler / 37 except 臂）——状态码不得漂移。

    审计要点：同一个领域异常在所有 handler 里状态码**一致**（这是「可单源化」的
    前提）；`approve` 的三个 404（SessionNotFound / ApprovalQueueMissing /
    ApprovalRequestMissing）**有意不可区分**（OBS-015）；`ApprovalAlreadyResolved`
    是 409 幂等已决而非 404。
    """
    assert {c.__name__: s for c, s in _DOMAIN_ERROR_STATUS.items()} == {
        "InvalidSessionId": 422,
        "SessionNotFound": 404,
        "WorkspaceNameInvalid": 422,
        # WS-6 / #169：`cwd` 形态/存在性非法（非绝对 / 不存在 / 不是目录）——与
        # workspace 名字非法同一个 422 语义（detail 文案区分）。它是
        # WorkspaceNameInvalid 的**子类**，但本表是**精确类型**索引，必须自己登记。
        "WorkspacePathInvalid": 422,
        "InvalidDecision": 422,
        "UnknownModel": 422,
        "InvalidForkBoundary": 422,
        # #823 / MM-02：发送消息引用的 attachment_id 不合法（形态 / 不存在 / 读不回）——
        # 入参错误（客户端可纠正），与读端点"未被事件引用"的 404 口径分开。
        "AttachmentReferenceInvalid": 422,
        # #934 M-05/M-06：读回时 id 未被本会话事件引用（PRD D5 / DSH
        # ATTACHMENT_NOT_REFERENCED）——与"从未上传 / 属于别的会话"不可区分的 404。
        "AttachmentNotReferenced": 404,
        # #824 / MM-03：发送端点的聚合上限与视觉门禁（落盘前判定）。数量超限 / 所选
        # 模型不支持视觉却附图 → 422（入参可纠正）；单消息图片总字节超限 → 413（载荷太大）。
        "TooManyAttachments": 422,
        "ModelDoesNotSupportImages": 422,
        "AttachmentMessageTooLarge": 413,
        "ActiveRunConflict": 409,
        # F6 / #635：手动压缩的两个类型化拒绝——同 409，但类型可区分（CLI 据此
        # 映射文案，不再靠错误字符串子串）。子类必须自己登记（精确类型索引）。
        "CompactionInProgress": 409,
        "CompactionConcurrentWrite": 409,
        # #1197 项 3：无可压缩早期轮的类型化拒绝——同为 409，但成因与上面两条
        # 相反（"没东西可压" vs "有人同时在动"），故独立成类而非 ActiveRunConflict
        # 子类；前端据 `reason="no_early_turns"` 与"摘要校验失败"区分开。
        "NoCompactableEarlyTurn": 409,
        "RecoveryConflict": 409,
        "ApprovalAlreadyResolved": 409,
        "SteerTargetNotFound": 409,
        "ApprovalQueueMissing": 404,
        "ApprovalRequestMissing": 404,
        "QueueItemNotFound": 404,
        # WS-3 / #153：按项目列会话时未注册的 workspace_id——与「项目存在但没有会话」
        # 必须可区分，所以是 404 而不是「空列表」（不变量 #21 同族：缺席不造假）。
        "WorkspaceNotFound": 404,
        # #266 cwd 守卫的专属子型（P3 跟进批）：「会话 cwd 没了/不是目录」从父类的
        # 「workspace_id 未注册」语义里拆出——HTTP 层同一 404（detail 文案区分），
        # handler 的 `except WorkspaceNotFound` 天然覆盖（同 WorkspacePathInvalid
        # 先例）。本表是精确类型索引，子类必须自己登记。
        "SessionCwdUnavailable": 404,
        # WS-4 / #154：会话↔项目的移动在当前状态下不成立（无 cwd 锚 / cwd 不属于该项目 /
        # 重排目标不在该项目账本里）——状态冲突而非入参非法，与 422 分开。
        "WorkspaceMoveInvalid": 409,
        # BUG-011：seq 冲突（并发写者抢先落盘 / 日志已损坏）——冲突不是「不存在」，
        # 必须与 SessionNotFound 的 404 区分开（旧行为把它翻成 404 掩蔽了日志损坏）。
        "SeqConflict": 409,
        # #565：events.jsonl 完整性闸门（完整坏行 / seq 断层或重复）拒绝恢复——与
        # SeqConflict 同为 409 但**不可重试**（损坏不因重试消失，detail 带脱敏定位
        # 记录引导人工修复）；沿用 BUG-011 同一逻辑：损坏不是「不存在」，404 会掩盖。
        "EventLogCorruptError": 409,
        # #1191（Phase 2）：项目/全局约束规则层存储读写失败（IO / 损坏文件）——与
        # EventLogCorruptError 同立场（存储损坏 = 状态对不上且不可重试）→ 409。
        "ScopeConstraintError": 409,
        # #172 / ADR-0029：会话是别的会话的 fork 父——不级联（删掉用户没选中的子会话）、
        # 不 orphan（留悬空来源链接），所以只有 409 诚实：请求形态没错、父也确实存在。
        "SessionHasChildren": 409,
        # ADR-0030 §4.6（#196）：supersede 目标不合法（不存在 / 非用户消息 / 是注入
        # 消息 / 已被取代 / 不是最新一条）——会话存在、请求形态也合法，是「当前状态
        # 不允许这次编辑」，所以是 409。刻意不翻 404：把「目标不对」谎报成「会话
        # 不存在」会让前端显示错误的失败原因。
        "SupersedeTargetInvalid": 409,
        "ProtectedFactReferenceInvalid": 409,
        # #1190：约束管理面板的撤销入口——目标 fact 不存在 → 404；目标已被取代
        # （非 active、不可主动撤销）→ 409。与 404 的「不存在」刻意分开（状态冲突，
        # 请求形态合法）。本表是精确类型索引，两个新类型各自登记。
        "ProtectedFactNotFound": 404,
        "ProtectedFactNotRevocable": 409,
        # #1191（Phase 2）：登记项目级约束时会话解析不出项目键（不在 git 仓库内）——
        # 请求在当前上下文不可执行，票面 §六.2 逐字定 422（不是 409 的引用问题）。
        "ProjectKeyUnavailable": 422,
        # #266：durable `session/started.cwd` 与沙箱映射/进程内 cache 指向不同目录——
        # 两侧目录可能都在，是**归属事实**矛盾（不是 404 的"目录没了"，也不是 422 的
        # "请求写错"）。续聊拒绝静默选边。
        "WorkspaceBindingConflict": 409,
        # F18-A / #282：会话有**未裁决**的审批时拒绝改权限档——409（状态冲突）。
        # 刻意与 `ActiveRunConflict`（同为 409）分开：那条是「有在途 run 就不许并发」，
        # 本条只针对「有待裁决会议」，与在途 run 本身无关。
        "PendingApprovalConflict": 409,
        # T3 / #308（ADR-0044 D1/D8/D9）：预算配置不可接受——下层声明越过生效上层
        # ceiling（迁移期 alias `max_steps` 已随 #320 移除：请求模型 `extra="forbid"`
        # 把它当未知字段 422，不再走本表）。与其余 422 同类（输入不可接受
        # 且未开工）而不是 409：冲突两侧都是**请求自身**的字段/声明，不涉及服务端
        # 当前状态（409 留给版本过期 / 已消耗之下等状态冲突）。父子三类各自登记
        # ——本表是精确类型索引。
        "BudgetRejection": 422,
        "BudgetCeilingExceeded": 422,
        # T4 / #312（ADR-0044 D9）：恢复暂停 run 的 CAS / ceiling 不成立（版本过期、
        # run_id 不是被暂停的那个、没有暂停 run、ceiling 没真高于已消耗）——请求
        # **形状**合法（那是上面三条 422 的口径），是"状态对不上"，所以是 409。
        "BudgetConflict": 409,
        # #368 / W-24：清理预览的 CAS token 过期（抄 Kubernetes resourceVersion 乐观
        # 并发）——预览后引用集变化即失效，请求形态合法、是状态对不上，所以是 409。
        "SnapshotTokenMismatch": 409,
    }


def test_http_error_reads_status_from_the_single_map():
    """detail 原样透传（各端点契约的 detail 文案不变），status 来自映射表。"""
    http = http_error(SessionNotFound("session 'x' not found"))
    assert http.status_code == 404
    assert http.detail == "session 'x' not found"


# ── WS-4 / #154：第二张表（workspace 包 / OS 词汇）──


def test_workspace_map_covers_every_workspace_exception():
    """`workspace` 包的每个领域异常都必须显式登记（`workspace_http_error` 直接索引）。"""
    missing = _all_subclasses(WorkspaceError) - set(_WORKSPACE_ERROR_STATUS)
    assert not missing, (
        "以下 workspace 领域异常未登记 HTTP 状态码："
        f"{sorted(c.__name__ for c in missing)}"
    )


def test_workspace_map_is_the_audited_contract():
    """WS-4 的项目端点审计结论——状态码不得漂移。

    关键区分：**未知目标**（无该项目 / 路径不存在）= 404；**路径存在但不是目录** =
    422（入参非法）；**账本序请求与账本现状冲突**（会话/锚点不在该项目账本里）= 409；
    **OS 拒绝该路径**（非法字符 EINVAL / 超长 ENAMETOOLONG，裸 `OSError`）= 422；
    **无权访问** = 403；**路径是目录但调用方要文件**（#191 读工作区文件，POSIX 的
    `IsADirectoryError`）= 422。
    `WorkspaceRegistryCorrupt` **刻意不登记**：索引损坏是服务端完整性故障，500 才诚实。
    """
    assert {c.__name__: s for c, s in _WORKSPACE_ERROR_STATUS.items()} == {
        "UnknownWorkspace": 404,
        "FileNotFoundError": 404,
        "UnknownLedgerEntry": 409,
        "NotADirectoryError": 422,
        "IsADirectoryError": 422,
        "OSError": 422,
        "PermissionError": 403,
    }


def test_workspace_map_covers_the_os_errors_create_can_raise():
    """`create()` 会原样透传的 OS 错误必须都有状态码——否则客户端可控路径换来 500。

    上一例只能枚举 `WorkspaceError` 子类，**发现不了"代码会抛的 OS 异常没登记"**，
    所以这条显式钉住：`os.stat` 的 EINVAL/ENAMETOOLONG 是裸 `OSError`、权限问题是
    `PermissionError`、目标不存在是 `FileNotFoundError`、不是目录是 `NotADirectoryError`。
    """
    for exc in (
        OSError(22, "Invalid argument"),
        PermissionError(13, "denied"),
        FileNotFoundError(2, "missing"),
        NotADirectoryError(20, "not a dir"),
    ):
        http = workspace_http_error(exc)
        assert 400 <= http.status_code < 500, f"{type(exc).__name__} → {http.status_code}"


def test_workspace_http_error_curates_the_os_detail():
    """detail 是**策展中文**（API-01，2026-09-13 真机验收）。

    此前 `str(exc)` 原样透传，于是同一个路径在"注册项目"里显示
    `[Errno 20] 不是目录: 'D:\\x\\readme.txt'`、在"目录浏览"里显示
    `不是目录：D:\\x\\readme.txt`——同一事实两种说法。现在两处共用本函数。
    """
    cases = [
        (NotADirectoryError(20, "不是目录", "D:/x"), 422, "不是目录：D:/x"),
        (FileNotFoundError(2, "missing", "D:/y"), 404, "目录不存在：D:/y"),
        (PermissionError(13, "denied", "D:/z"), 403, "无权限访问：D:/z"),
        (OSError(22, "Invalid argument", "C:/bad<name>"), 422, "路径不可用：C:/bad<name>"),
    ]
    for exc, status, detail in cases:
        http = workspace_http_error(exc)
        assert http.status_code == status, f"{type(exc).__name__} → {http.status_code}"
        assert http.detail == detail, f"{type(exc).__name__} → {http.detail!r}"


def test_workspace_http_error_prefers_the_callers_canonical_path():
    """调用方给的 canonical 优先于 `OSError.filename`（host/dirs 用这条保证路径已规范化）。"""
    http = workspace_http_error(NotADirectoryError(20, "不是目录", "D:/raw"), path="D:/canonical")
    assert http.detail == "不是目录：D:/canonical"


def test_workspace_http_error_keeps_str_when_the_path_is_unknown():
    """两个路径来源都拿不到时**退回 `str(exc)`**：宁可文案粗糙，也不丢信息。

    `OSError.filename` 并非总有（手写异常、某些包装层）；这条钉住"退路不丢信息"。
    """
    bare = OSError(22, "Invalid argument")
    assert workspace_http_error(bare).detail == str(bare)


def test_workspace_http_error_does_not_dress_domain_errors_as_path_errors():
    """`WorkspaceError`（非 OS 异常）**原样透传**，不被套上"路径不可用："模板。

    同一个入口也接 `UnknownWorkspace` / `UnknownLedgerEntry`——它们的消息自带语义
    （"账本里没这条"），套路径模板会把事实说错。
    """
    ledger = UnknownLedgerEntry("会话不在该项目账本里：s-1")

    http = workspace_http_error(ledger)

    assert http.status_code == 409
    assert http.detail == str(ledger)


# ── MEM-4 / #159：第三张表（memory 领域 / 归属词汇）──


def test_memory_map_covers_every_domain_exception():
    """`memory` 包的每个领域异常都必须显式登记（`memory_http_error` 沿 MRO 查找）。

    与另外两张表同款的**正确性前提**：MRO 上一行都不中的类型一旦被端点捕获就是 KeyError，
    所以在这里先红，而不是等到线上把一个 404 变成 500。

    #1440 P2-1 / P4-5：网只罩 `MemoryDomainError` 子类是不够的——`memory_http_error` 实际
    接得住任何 `PermissionError` 子类（`MemoryContentRejected` 不在 `MemoryDomainError`
    名下）。所以遍历 `PermissionError` 子类 + 领域异常。
    """
    covered = set(_MEMORY_ERROR_STATUS)
    reachable = _all_subclasses(MemoryDomainError) | _all_subclasses(PermissionError)
    missing = {c for c in reachable if not covered & set(c.__mro__)}
    assert not missing, (
        "以下会流经 `memory_http_error` 的异常类沿 MRO 查不到状态码："
        f"{sorted(c.__name__ for c in missing)}"
    )


def test_memory_map_is_the_audited_contract():
    """记忆端点的错误语义——状态码不得漂移。

    关键区分：**未知记忆 id** = 404（用户对着一个具体 id 点删除，"这条不在了"要报出来，
    不是静默成功）；**存在但属于别人** = 403（领域层的归属校验如实上报，不伪装成 404）。
    `ValueError`（"要了 SESSION scope 却没有可信绑定"）**刻意不登记**：按 id 操作到会话记忆
    已由 `row_namespace_matches` 归入"不是你的记忆"，真冒出它说明是我们自己的上下文处理
    写错了，500 才诚实。
    """
    assert {c.__name__: s for c, s in _MEMORY_ERROR_STATUS.items()} == {
        "MemoryNotFound": 404,
        "PermissionError": 403,
    }


def test_memory_http_error_preserves_detail_and_rejects_unregistered_types():
    error = MemoryNotFound("mem-1")
    http = memory_http_error(error)
    assert http.status_code == 404
    assert "mem-1" in http.detail

    assert memory_http_error(PermissionError("不属于当前用户")).status_code == 403

    # 未登记类型是编码错误：MRO 上一行都不中 → KeyError（由覆盖测试先红挡住），不静默 500。
    with pytest.raises(KeyError):
        memory_http_error(ValueError("session binding missing"))


def test_memory_http_error_resolves_subclasses_along_mro():
    """#1440 P2-1：子类按 MRO 命中父类那一行，detail 保留真因。

    精确类型索引曾让 `MemoryContentRejected`（`PermissionError` 子类）KeyError → 500，
    而基线对同样内容报 403。子类的语义与父类一致，只是文案说真因。
    """
    class _UnregisteredDenial(PermissionError):
        """一个**不是** `MemoryDomainError` 的授权拒绝（MRO 查表必须命中父类那行）。"""

    for cls in (MemoryContentRejected, _UnregisteredDenial):
        http = memory_http_error(cls("真因文案"))
        assert http.status_code == 403, cls.__name__
        assert http.detail == "真因文案"



# ── #515：第四张表（storage 共享库写锁词汇）──


def test_storage_map_is_the_audited_contract():
    """写锁重试耗尽 = 「服务端暂时不可用」→ 503（可重试），不是 500（服务端 bug）。

    具体 errno / SQLite 错误码在下方按主码验证；未登记类型仍不进固定类型表。
    """
    assert _STORAGE_ERROR_STATUS == {StorageBusyError: 503}


def _sqlite_storage_error(code: int, name: str) -> sqlite3.Error:
    error = sqlite3.OperationalError(name)
    error.sqlite_errorcode = code
    error.sqlite_errorname = name
    return error


@pytest.mark.parametrize(
    "exc",
    [
        OSError(errno.EFBIG, "File too large"),
        OSError(errno.ENOSPC, "No space left on device"),
        _sqlite_storage_error(sqlite3.SQLITE_FULL, "SQLITE_FULL"),
        _sqlite_storage_error(sqlite3.SQLITE_IOERR, "SQLITE_IOERR"),
        _sqlite_storage_error(sqlite3.SQLITE_IOERR_WRITE, "SQLITE_IOERR_WRITE"),
    ],
    ids=["efbig", "enospc", "sqlite-full", "sqlite-ioerr", "sqlite-ioerr-write"],
)
def test_storage_capacity_and_io_errors_map_to_safe_503(exc: Exception):
    error = storage_http_error(exc)
    assert error.status_code == 503
    assert error.detail == "Persistent storage is unavailable"


def test_unclassified_operational_error_has_no_storage_status():
    exc = sqlite3.OperationalError("database is malformed")
    assert storage_http_status(exc) is None
    with pytest.raises(KeyError):
        storage_http_error(exc)


def test_storage_busy_maps_to_503_with_detail():
    exc = StorageBusyError("SQLite 写锁竞争重试 4 次仍超时")
    error = storage_http_error(exc)
    assert error.status_code == 503
    assert error.detail == str(exc)
