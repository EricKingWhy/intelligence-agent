"""SessionService — 会话领域服务（T1 / #131；消费方见 #248）。

从 Web FastAPI handlers 抽出的 session 生命周期逻辑，**Web 传输层是它唯一的构造方**
（`web/app.py::session_service()`）；CLI 不构造本类，只从本模块取纯领域函数
（`inherit_parent_model` 等）。HTTP 是传输层，不进本模块；领域异常由调用方翻译为
HTTP/CLI 响应。

设计原则（PRD §4）：
- Web FastAPI handler 只做参数校验 + 调用 SessionService + 响应封装。
- 所有真相来自 append-only JSONL + Session 单一事实源（不变量 #22）。
- Tool 只有一条执行路径（不变量 #7）：审批回传统一汇聚到 ToolExecutor callback。

本模块是 T1 纯重构产物——无行为变化，现有测试保持 green。

候选 2（架构深化，纯结构重构）把三块高内聚的领域逻辑抽到兄弟模块，本模块保留
``SessionService`` 门面并重新导出全部公开符号，因此所有既有导入路径
（``from agent_harness.session.service import X``）与调用点均不变：

- ``session/errors.py``       —— 领域异常层级（14 个类）
- ``session/model_switch.py`` —— 会话级模型切换（MODEL_CHANGED 唯一写入口）
- ``session/approval.py``     —— 交互式审批 callback 构建 + 延迟绑定容器

``build_runtime`` 仍在本模块以模块级名字导入：``tests/web/test_web_phase5_permission.py``
用 ``monkeypatch.setattr(service_module, "build_runtime", ...)`` 打桩，名字必须在场。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import stat
import subprocess
import time
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack, asynccontextmanager, contextmanager, suppress
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from decimal import Decimal
from functools import partial
from pathlib import Path, PureWindowsPath
from typing import TYPE_CHECKING, Any, ClassVar, Protocol, TypeVar, runtime_checkable
from uuid import uuid4

import anyio

from agent_harness.agent.budget import (
    BudgetConflict,
    BudgetRejection,
    LocalFuse,
    resolve_local_fuse,
)
from agent_harness.agent.profiles import BUILTIN_PROFILES, declared_turn_ceiling
from agent_harness.agent.resume_evidence import (
    ResumeEvidence,
    StuckEvidencePort,
    evidence_port,
    paused_policy_inputs,
    relevant_steer_seq,
)
from agent_harness.agent.run_budget import (
    CLOSEOUT_DETERMINISTIC,
    REASON_STUCK,
    REASON_USER_INPUT,
    RESUME_BASIS_USER_INPUT,
    TRIGGER_USER_INPUT,
    BudgetConsumed,
    LaunchRunBudget,
    PausedRun,
    RunBudgetState,
    RunLimits,
    SessionBudgetPort,
    SessionLimits,
    build_limits_snapshot,
    build_pause_data,
    build_resume_data,
    derive_run_budget,
    deterministic_continuation,
    latest_paused_run,
    latest_run_id,
    project_budget,
    run_limits_from_request,
    session_budget_key,
    session_limits_from_request,
    session_resume_headroom_ok,
    stuck_resume_evidence,
    validate_resume,
)
from agent_harness.assembly import build_runtime
from agent_harness.context.window import append_context_window_change
from agent_harness.logging import log_event
from agent_harness.model.accounting import HARNESS_MODEL_ACCOUNTING
from agent_harness.sandbox.paths import canonical_workspace_path, is_absolute_path
from agent_harness.session.amend import AmendOptions, amend_kwargs
from agent_harness.session.approval import (
    LEGACY_V1_DEFAULTS_MIGRATION,
    LEGACY_V1_DEFAULTS_WARNING,
    PERMISSION_DEFAULTS_VERSION,
    PERMISSION_DEFAULTS_VERSION_KEY,
    SESSION_AUTO_APPROVE_KEY,
    SESSION_PERMISSION_MODE_KEY,
    PermissionChange,
    append_approval_revoke,
    append_fact_revocation,
    append_legacy_defaults_migration,
    append_permission_change,
    derive_approval_grants,
)
from agent_harness.session.approval import (
    InteractiveCallbackHolder as _InteractiveCallbackHolder,
)
from agent_harness.session.approval import (
    build_approval_callback as _build_approval_callback_impl,
)
from agent_harness.session.approval import (
    effective_auto_approve as _effective_auto_approve,
)
from agent_harness.session.approval import (
    effective_permission_mode as _effective_permission_mode,
)
from agent_harness.session.ask_user_timeout import (
    ExpireOutcome,
    ask_user_timeout_message_for_minutes,
    ask_user_timeout_minutes_from_payload,
    latest_pending_input_request,
    pending_ask_user_request_id,
    pending_input_request,
)
from agent_harness.session.board_projection import get_board_projection_store
from agent_harness.session.cwd import session_cwd
from agent_harness.session.derive import (
    KIND_QUEUE,
    KIND_STEER,
    PROGRESS_CONFIRM_ORIGIN,
    UndeliveredInput,
    collect_dangling,
    derive_protected_facts,
    detect_dangling,
    has_delegation_marker,
    is_direct_user_input_event,
    undelivered_inputs,
    validate_user_fact_links,
    validate_user_protected_fact_annotations,
)
from agent_harness.session.errors import (
    ActiveRunConflict,
    ApprovalAlreadyResolved,
    ApprovalQueueMissing,
    ApprovalRequestMissing,
    AttachmentMessageTooLarge,
    AttachmentReferenceInvalid,
    CompactionConcurrentWrite,
    CompactionInProgress,
    EventLogCorruptError,
    InvalidDecision,
    InvalidForkBoundary,
    InvalidSessionId,
    ModelDoesNotSupportImages,
    NoCompactableEarlyTurn,
    PendingApprovalConflict,
    ProjectKeyUnavailable,
    ProtectedFactNotFound,
    ProtectedFactNotRevocable,
    ProtectedFactReferenceInvalid,
    QueueItemNotFound,
    RecoveryConflict,
    SeqConflict,
    SessionCwdUnavailable,
    SessionHasChildren,
    SessionNotFound,
    SessionServiceError,
    SnapshotTokenMismatch,
    SteerTargetNotFound,
    SupersedeTargetInvalid,
    TooManyAttachments,
    UnknownModel,
    WorkspaceBindingConflict,
    WorkspaceNameInvalid,
    WorkspaceNotFound,
    WorkspacePathInvalid,
)
from agent_harness.session.event import (
    ARTIFACT_CREATED,
    ARTIFACT_EXTERNALIZED,
    CONTEXT_COMPACTION_FAILED,
    EVIDENCE_RECORDED,
    FORK_IN_PROGRESS,
    MESSAGE_QUEUED,
    MESSAGE_SUPERSEDED,
    PERMISSION_CHANGED,
    PERMISSION_RESOLVED,
    QUEUE_CANCELLED,
    QUEUE_CONSUMED,
    RUN_PAUSED,
    RUN_RESUMED,
    SESSION_FORKED,
    SESSION_RESUMED,
    SESSION_STARTED,
    STEER_APPLIED,
    STEER_REQUESTED,
    TOOL_APPROVAL_REQUESTED,
    TOOL_RESULT,
    USER_INPUT_REQUESTED,
    USER_MESSAGE,
    SessionEvent,
    _utc_now_iso,
)
from agent_harness.session.evidence import (
    EvidenceManifest,
    EvidenceOutcome,
    apply_evidence_recorded,
    compute_evidence_manifest,
    derive_evidence_state,
    evaluate_evidence_freshness,
)
from agent_harness.session.goal import (
    APPROVAL_REQUIRED_CODE,
    GOAL_ORIGIN,
    NO_PROGRESS_CODE,
    GoalOutcome,
    GoalPhase,
    GoalState,
    append_goal_change,
    effective_goal,
    goal_rounds_stalled,
    render_goal_round_prompt,
)
from agent_harness.session.interrupt import detect_unterminated_runs
from agent_harness.session.model_switch import (
    ModelChange,
    ModelTarget,
    append_model_change,
    assert_model_resolvable,
    current_model_selection,
    current_reasoning_effort,
    inherit_parent_model,
    resolve_model_target,
)
from agent_harness.session.model_switch import (
    amend_with_session_model as _amend_with_session_model,
)
from agent_harness.session.model_switch import (
    restore_policy_inputs as _restore_policy_inputs,
)
from agent_harness.session.progress import (
    PROGRESS_VERIFY_EXTERNALLY_EDITED,
    PROGRESS_VERIFY_OK,
    ProgressVerification,
    ProgressWriteOutcome,
    progress_paths,
    read_progress_file_version,
    render_external_edit_instruction,
    verify_progress_file,
    write_progress_file,
)
from agent_harness.session.queue import QueuedMessage, SteerRequest
from agent_harness.session.scoped_constraints import (
    ConstraintScope,
    ScopedConstraint,
    ScopedConstraintStore,
    covering_fact_id,
    effective_project_key,
    normalized_fact_value,
    project_label_for_key,
)
from agent_harness.session.session import Session, validate_event_seq
from agent_harness.session.store import (
    EventLogIntegrity,
    JsonlSessionStore,
    SessionSummaryStats,
    WorkspaceRef,
)
from agent_harness.session.task import (
    TaskOutcome,
    TaskState,
    apply_acceptance,
    apply_acceptance_release,
    apply_acceptance_revision,
    apply_task_definition,
    apply_verification,
    derive_task_state,
    validate_criteria,
)
from agent_harness.session.workflow import (
    WorkflowMode,
    append_workflow_mode_change,
)
from agent_harness.storage.artifact import ARTIFACT_ID_PATTERN, SESSION_KEY_PATTERN
from agent_harness.storage.delegation_tree import (
    SessionBudgetHandle,
    SessionToolLimitsPurge,
)
from agent_harness.storage.local_artifact import delete_local_artifacts
from agent_harness.storage.operation import OperationState, needs_reconcile
from agent_harness.storage.readonly_fs import discard_local_artifacts
from agent_harness.storage.session_meta import SessionMeta
from agent_harness.tooling.approval import (
    ApprovalCallback,
    ApprovalResponse,
    PermissionDecision,
)
from agent_harness.tooling.approval_queue import PendingApprovalQueue
from agent_harness.tooling.approve_policy import PolicyGranularity
from agent_harness.tooling.contract import PermissionPolicy, ToolReconcileInfo
from agent_harness.tooling.user_input import USER_INPUT_TOOL_NAMES
from agent_harness.tools.git import git_head_command

if TYPE_CHECKING:
    from collections.abc import Awaitable, Callable, Mapping, Sequence
    from contextlib import AbstractAsyncContextManager

    from langchain_core.language_models import BaseChatModel

    from agent_harness.capability.base import CapabilityRegistry
    from agent_harness.capability.wiring import CapabilityWiring
    from agent_harness.config import Settings
    from agent_harness.context.builder import ContextBuilder
    from agent_harness.model.config import ModelConfig
    from agent_harness.recovery.scan import ForkScanResult, InterruptionScanResult
    from agent_harness.sandbox.registry import WorkspaceRegistry
    from agent_harness.session.queue import MessageQueueManager
    from agent_harness.session.runmanager import (
        ManagedRun,
        RunManager,
        SessionFollower,
        Subscriber,
    )
    from agent_harness.storage.checkpoint import CheckpointStore
    from agent_harness.storage.operation import OperationLedger
    from agent_harness.storage.session_meta import SessionMetaStore
    from agent_harness.storage.sqlite import (
        SqliteCheckpointStore,
        SqliteOperationLedger,
        SqliteSessionMetaStore,
    )
    from agent_harness.transport.contract import SqliteTransportLedger
    from agent_harness.workspace.index import WorkspaceIndex


logger = logging.getLogger(__name__)

#: 归档审计里的入口标识（#171 AC6 的字段之一）。两个路由（归档 / 取消归档）共用同一份
#: 字面量——审计格式只此一处定义，免得两个入口各写一套、迟早漂移成对不上账的记录
#: （`memory/audit.py::ENTRY_*` 同款）。
ARCHIVE_ENTRY_API = "api"

#: 陈旧账行名清除通道（#616）的 API 入口标识，写进 `session_budget_events` 审计的
#: `source` 字段。与 `ARCHIVE_ENTRY_API` 同一份定义/同款风格——Web 端点只引用这一处。
PURGE_ENTRY_API = "api"

#: 手动上下文压缩通道（#635）的 API 入口标识，与 `PURGE_ENTRY_API` 同款。CLI 侧
#: 对应 `cli.py::COMPACT_ENTRY_CLI`（瘦触发器传入）。
COMPACT_ENTRY_API = "api"


# ── 领域异常 ──────────────────────────────────────────────────────────
# 定义已移至 session/errors.py（候选 2 纯结构重构）；此处重新导出，
# 保持 `from agent_harness.session.service import SessionNotFound` 等导入路径不变。

#: session_id 安全校验正则——名字段，不是路径。
#: store.read_events 直接 ``self._root / session_id`` 拼路径：不校验时
#: 反斜杠段在 win32 上可越出 sessions 根目录，盘符段可整体替换基路径。
#: 规则本体在 `storage/artifact.py`（artifact 存储键的 session 段是同一条规则，
#: 那边要把它拼进 artifact 根目录的路径——一份定义，两处使用）。
_SESSION_ID_PATTERN = SESSION_KEY_PATTERN

#: 非 live 追加路径撞上 seq 冲突时的重试次数（BUG-011）。
#: 「读快照 → 取号 → append」不是原子的：并发写者可能在本请求读完之后落盘同号，
#: 此时 store 的 seq 守卫拒写。重读快照即可拿到新号——3 次足够覆盖真实并发度
#: （真机现场是双击产生的两个请求），持续竞争则把 SeqConflict 抛给上层。
_WRITE_CONFLICT_ATTEMPTS = 3

#: #1191（Phase 2）：非会话级（规则层）作用域词表 = 注解 `scope` 里落在规则层的取值。
#: 从 `ConstraintScope` 派生而不是再写一遍字面量——本文件内规则层作用域词表只此一处
#: （审查 finding S-b2）。注意 DTO 侧（`agent_harness.web.protected_facts`）另有
#: `Literal[...]` 字面量，属该层独立校验，不在此口径内。
_SCOPED_SCOPE_VALUES = frozenset(
    (ConstraintScope.PROJECT.value, ConstraintScope.GLOBAL.value)
)

#: #516 列表路径专用的 to_thread 限流器（模块级单例：SessionService 每次调用现造，
#: 实例字段挂不住跨请求状态）。anyio 默认 40 线程会把 100 并发突发切成 ~3 波——
#: store 的单飞闸门只能把每波各坍缩成 1 次扫描（每突发 3 次）；容量 100 让整批
#: 突发同拍过闸 → **每突发 1 次扫描**（4000 会话实测 p95 914–1131ms → 719–776ms，
#: AC <1s 由贴线转为有裕度）。只作用于默认列表路径的三个卸载点（id 现扫 / 窗口
#: refs / 批量摘要），全局默认限流器不动——其他 to_thread 消费者行为零变化。
_LIST_SYNC_LIMITER = anyio.CapacityLimiter(100)


@dataclass(frozen=True)
class SessionContextCompaction:
    """手动上下文压缩（#635）的结果 DTO（Web / CLI 共用的渲染来源）。

    `bracket_id is None` / `compacted_turn_count == 0` 表示**水位过低无需压缩**
    （无可压缩的早期轮）或**写前**校验闸门失败（失败记录已落
    `context/compaction_failed`）——两种情况都**零 bracket 写入**。**写后**复核失败
    （bracket 三事件已落盘、重投影确认不一致 / 仍越硬护栏）不在此 DTO 表达：服务层
    抛 `CompactionPostWriteError` 响亮失败（F2 #635），因为历史已多出 bracket，谎报
    "未改动"会与事实冲突。`tokens_before/after` 是 messages-only 投影
    估算（同一口径，可直接相减展示）。`dry_run=True` 时 `compacted_turn_count`
    是"将压缩"的预览（1 = 有可压缩窗口），`tokens_before == tokens_after`。
    """

    bracket_id: str | None
    source_seq_start: int | None
    source_seq_end: int | None
    tokens_before: int
    tokens_after: int
    compacted_turn_count: int
    summary_model: str | None
    dry_run: bool


def validate_session_id(session_id: str) -> str:
    """校验 session_id 是否为单个安全名字段。

    正则 ``[A-Za-z0-9_-]{1,128}`` 保证只接受字母、数字、下划线、连字符，
    拒绝含 ``/`` ``\\\\`` ``.`` 等路径分隔符的输入（路径穿越防护）；
    长度上限 128（#517 BUG-07）：无上限时超长 id 直达文件系统（Linux
    errno 36 → 500，Windows → 404），128 与 uuid4 hex 生成形态同量级，
    两个平台的文件名上限（255）之内。

    :returns: 校验通过的 session_id（原值返回）。
    :raises InvalidSessionId: session_id 含非法字符、为空或超长。
    """
    if not _SESSION_ID_PATTERN.fullmatch(session_id):
        raise InvalidSessionId(
            f"session_id 只接受单个安全名字段：{session_id!r}"
        )
    return session_id


def _has_procedural_rule_signal(
    events: list[SessionEvent], input_kind: str, input_id: str,
) -> bool:
    """Recover the user's explicit rule signal from its durable queue/steer event."""
    if input_kind == KIND_QUEUE:
        event_type, id_field = MESSAGE_QUEUED, "queue_id"
    elif input_kind == KIND_STEER:
        event_type, id_field = STEER_REQUESTED, "steer_id"
    else:
        return False
    return any(
        event.type == event_type
        and event.data.get(id_field) == input_id
        and event.data.get("remember_as_procedural_rule") is True
        for event in events
    )


def _last_user_message_is_goal_round(events: list[SessionEvent]) -> bool:
    """最近一条用户消息是否由自动续跑产生（用于区分"该检查无进展"的运行）。"""
    for event in reversed(events):
        if event.type == USER_MESSAGE:
            return event.data.get("origin") == GOAL_ORIGIN
    return False


#: #1359 阶段 3：终态驱动的 per-session 串行化。快速收敛的自动轮次可能在
#: ``deliver_next_undelivered`` 还没记完 ``round_started`` / ``queue/consumed``
#: 前就再次终态，嵌套的 ``on_run_terminal`` 会读到"同一轮仍待投递"而漏续跑。
#: 锁覆盖「判定 → 入队 → 投递」，其中投递会等到 ``run_id``（``wait_run_id``，5s
#: 上限）——即持锁跨了 run 启动等待，刻意如此：``round_started`` 的记账必须排在
#: 同一 session 的下一次判定之前。等 run_id 不会反向依赖本锁（run_id 在
#: ``begin_run`` 早期就落盘），因此无死锁。
#: 与 ``SessionService._compact_in_flight`` 同一条寿命理由：Service 可能是每
#: 请求新建的，状态必须进程级共享。每 session 一把、从不回收——量级等于活跃会话
#: 数，除非单进程跑上万会话否则不值得加清理。
_TERMINAL_DRIVE_LOCKS: dict[str, asyncio.Lock] = {}


def _terminal_drive_lock(session_id: str) -> asyncio.Lock:
    lock = _TERMINAL_DRIVE_LOCKS.get(session_id)
    if lock is None:
        lock = asyncio.Lock()
        _TERMINAL_DRIVE_LOCKS[session_id] = lock
    return lock


# ── 数据载体 ──────────────────────────────────────────────────────────
# AmendOptions 已移至 session/amend.py（候选 2 后续修正：消除 model_switch ↔
# service 的双向导入环）。本模块从那里重新导出，既有导入路径不变。


def _profile_turn_ceiling(amend: AmendOptions | None) -> int | None:
    """生效档位声明的 local turn ceiling（`None` = 不声明、继承 Deployment）。

    取的是 `build_runtime` 会用的**同一个档位**（`amend.agent_profile`，None ⇒ `main`）：
    生效 fuse 与真正跑起来的 profile 必须是同一个档位的声明，否则"请求可越过档位
    ceiling"会静默成立（ADR-0044 D1/D7，判定见 `agent/budget.py`）。
    """
    return declared_turn_ceiling(amend.agent_profile if amend is not None else None)


def _delegated_child_agent_profile(events: list) -> str | None:
    """判定"这是委派子会话"并给出它的 AgentSpec 档位名（`#372`）。

    恢复期的 AgentSpec 来源（票面决定性调研点）：spawn 时 `session/started` 的
    信封 `agent_id` 写的就是 `spec.name`（`multiagent/provider.py` 的
    `session.append(SESSION_STARTED, {...}, agent_id=spec.name)`），且
    `SessionEvent.agent_id` 随 JSONL 持久化；生产 provider 的 profiles 就是
    `BUILTIN_PROFILES`（capability wiring 构造 `InProcessSubagentProvider()`，
    无自定义注入点）。data 里的 `delegation_tree_id` 是 spawn 标记（同一处写入）。

    非委派会话返回 None——main / fork / 普通会话的恢复行为逐字不变。委派标记
    在而 `agent_id` 缺失 / 指向 `main` / 不是已知档位 ⇒ 响亮失败：那意味着无法
    按子会话自己的 spec 重建授权，静默落到 None 等于给恢复入口开全集工具面
    （ADR-0048 残余 16 的红线：放开恢复入口必须与授权重建一起成立）。
    """
    first = events[0] if events else None
    # 委派标记判据与 `derive.session_is_delegated_child` 同源（#1085 修回 P3-2）；
    # 分歧语义保留：标记在而 agent_id 不可解析时这里响亮失败（fail-closed 的
    # 另一面：无法按子会话自己的 spec 重建授权，就不放行恢复）。
    if first is None or not has_delegation_marker(first):
        return None
    agent_id = first.agent_id
    if agent_id is None or agent_id == "main" or agent_id not in BUILTIN_PROFILES:
        raise ValueError(
            f"委派子会话的 session/started.agent_id={agent_id!r} 无法解析为"
            "可重建收窄工具面的子代理档位；拒绝以全集工具面恢复（#372）"
        )
    return agent_id


def _run_limits(
    *,
    max_agent_turns_total: int | None,
    max_model_requests: int | None,
    max_total_tokens: int | None,
    max_cost_usd: Decimal | str | float | None,
    deadline_at: Any = None,
    tool_call_limits: Mapping[str, Any] | None = None,
) -> RunLimits:
    """run 作用域 ceiling → `RunLimits`（形态校验 + 可执行性判定）。

    规则本体在 `agent/run_budget.py::run_limits_from_request`（Web / CLI 共用同一份，
    422 的口径只有一处）；这里只把本部署的**账目能力声明**绑上——`HARNESS_MODEL_ACCOUNTING`
    是部署事实，不是请求事实。

    `tool_call_limits`（`#314`）：per-tool 绝对配额（工具名 → 正整数）。**形态**在这里判
    （`parse_tool_call_limits`，非法即 422）；「名字已注册」判不了——注册表是
    `build_runtime` 的产物，那条判定在装配层（`validate_tool_call_limits_registered`），
    同样在首个 Provider 请求之前。

    `deadline_at`（`#315`）：绝对截止时刻（RFC 3339 UTC 文本或 `datetime`；`None` = 不设）。
    只判**形状**（`parse_deadline_at`，非法即 422）；"已经过去了"不是形状错误——开工给一个
    已到点的 deadline 等于立刻到点（即时暂停），恢复给一个已过去的时刻由
    `validate_resume` / `resume_headroom_ok` 按 409 拒绝。deadline **不**受"可执行性"
    约束：它由 Runtime 在接纳点判，不依赖 Provider 链的能力（`run_limits_from_request`）。
    """
    return run_limits_from_request(
        max_agent_turns_total=max_agent_turns_total,
        max_model_requests=max_model_requests,
        max_total_tokens=max_total_tokens,
        max_cost_usd=max_cost_usd,
        deadline_at=deadline_at,
        tool_call_limits=tool_call_limits,
        accounting=HARNESS_MODEL_ACCOUNTING,
    )


def _session_limits(
    *,
    max_agent_turns_total: int | None,
    max_model_requests: int | None,
    max_total_tokens: int | None,
    max_cost_usd: Decimal | str | float | None,
    deadline_at: Any = None,
    tool_call_limits: Mapping[str, Any] | None = None,
    max_delegations: int | None = None,
) -> SessionLimits:
    """session 作用域 ceiling → `SessionLimits`（`#318`；`budget.session.*`）。

    与 `_run_limits` 同一条纪律：规则本体在
    `agent/run_budget.py::session_limits_from_request`（Web / CLI 共用，422 只有一处
    ——形态、`max_delegations` 的正整数域、token / cost 的可执行性都在那里判）；
    这里只绑本部署的账目能力声明。任何一维都没配 ⇒ 全 `None` 的默认形状
    （ceiling 全空 = 永不因 session 预算暂停；账照记）。
    """
    return session_limits_from_request(
        max_agent_turns_total=max_agent_turns_total,
        max_model_requests=max_model_requests,
        max_total_tokens=max_total_tokens,
        max_cost_usd=max_cost_usd,
        deadline_at=deadline_at,
        tool_call_limits=tool_call_limits,
        max_delegations=max_delegations,
        accounting=HARNESS_MODEL_ACCOUNTING,
    )


# ── 模型切换 / Fork 领域逻辑 ────────────────────────────────────────
# current_model_selection / resolve_model_target / append_model_change /
# inherit_parent_model / assert_model_resolvable 已移至 session/model_switch.py
# （候选 2）；本模块从那里重新导出，CLI / Web 调用点不变。


@dataclass(frozen=True)
class LaunchResult:
    """create_and_launch / resume_and_launch 的返回束。

    Web 层用 run + subscriber 组装 SSE；CLI 层可直接 await run.task
    或忽略 run（自有驱动路径）。

    #204：`launch=False` 的只建路径返回 `run=None`/`subscriber=None`——
    没有 run 就没有订阅句柄，None 是诚实的"不存在"，调用方据此不组 SSE。

    `local_fuse`（#308）：本次 run 生效的 local fuse 与来源，**只读投影**的数据面
    （车票 Must Do）。Web 层把它映射成响应头（`X-Local-Max-Agent-Turns` /
    `X-Local-Fuse-Source`，用了旧 alias 时另加 `Deprecation` 与 `Warning`）；CLI 与
    后续票直接读字段。解析发生在本结果被构造**之前**——越权/冲突已在开工前拒绝。

    `run_budget`（`#312`）：本次执行用的 run 作用域账本上下文（新 run = 初始
    ceiling + version 1；同 run 续跑 = 同一 run_id + 新 version + 抬高后的绝对
    ceiling + 暂停时的 consumed 快照）。它**不进响应头**：真源是 `run/started`
    与 `run/resumed` 事件，这个字段只让调用方（CLI / 测试 / Web 日志）核对
    "这次启动用的是哪个 run 账本"。

    `warnings`（#358 / W-14）：本次启动产生的**用户向**一次性提示（如旧 Session
    沿用旧默认权限矩阵）。空列表 = 无提示。Web 层目前没有现成的 warnings 透传
    通道，此字段先留给调用方；不为它新造通道。
    """

    session: Session
    run: ManagedRun | None
    subscriber: Subscriber | None
    local_fuse: LocalFuse | None = None
    run_budget: LaunchRunBudget | None = None
    warnings: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class StreamReconnectHandle:
    """stream_reconnect 的返回束：重放事件 + 在途订阅句柄。"""

    events: list  # list[SessionEvent]
    run: ManagedRun | None
    subscriber: Subscriber | None
    replay_upto: int
    latest_seq: int


@dataclass(frozen=True)
class StreamFollowHandle:
    """stream_follow 的返回束：重放事件 + **会话级**订阅句柄（`#1014` A-opt）。"""

    events: list  # list[SessionEvent]
    follower: SessionFollower
    latest_seq: int


@dataclass(frozen=True)
class ApprovalDecision:
    """审批决策解析结果。"""

    decision: PermissionDecision
    response: ApprovalResponse


@dataclass(frozen=True)
class SendMessageResult:
    """send_message 的返回束——三种结果分支。

    - launched：idle session，直接起了新 run。
    - queued：活跃 run，消息已排队。
    - steered：活跃 run + mode=steer，请求已注册。
    """

    status: str  # "launched" | "queued" | "steered"
    session: Session | None = None
    run: ManagedRun | None = None
    subscriber: Subscriber | None = None
    queued_message: QueuedMessage | None = None
    steer_request: SteerRequest | None = None
    #: launched 分支的生效 local fuse（#308）。queued / steered **不消费**预算
    #: （`11 §6.1` 只把 budget 挂在"idle 会话消息启动"上）——那两条分支因此是 None：
    #: 不是"解析失败"，而是"本条请求没有产生 run"。
    local_fuse: LocalFuse | None = None

    def to_response(self) -> dict[str, str]:
        """Web 层 queued/steered 分支返回体（launched 走 SSE 不经此）。

        始终包含 ``status``；queued 附 ``queue_id``，steered 附
        ``steer_id``——前端据此更新本地占位状态/取消按钮。
        """
        if self.status == "queued" and self.queued_message is not None:
            return {"status": "queued", "queue_id": self.queued_message.queue_id}
        if self.status == "steered" and self.steer_request is not None:
            return {"status": "steered", "steer_id": self.steer_request.steer_id}
        return {"status": self.status}


@dataclass(frozen=True)
class ReconcileDecision:
    """一条用户显式裁决（#547 四裁决合同）：tool_call_id + ``ReconcileVerdict`` 值。

    verdict 用字符串承载（HTTP/CLI 传输词汇），合法性在 `recover` 预检里统一
    校验（``InvalidDecision`` 422）——规则单一来源，不在传输层复述。

    ``source``（#357 W-13 契约 3）：用户来源自陈（如「我查了外部系统」），
    有值时随裁决逐字进 ``reconcile_meta``。带默认值 ⇒ #547 旧构造点零迁移。
    """

    tool_call_id: str
    verdict: str
    source: str | None = None


@dataclass(frozen=True)
class SessionDeletionStats:
    """`delete_session` 的结果束（#172 / ADR-0029）：删了什么，可核对。

    计数不是装饰：前端要拿它写"已删除 N 条事件、从 M 个项目解除"的确认回执；
    也因为七个删除步骤全是幂等的，"删了 0 条事件"必须能被看见（重跑自愈时）。
    """

    session_id: str
    #: 删除前日志里的事件条数（取自 `read_session_summary`，与列表页同一条判据）。
    events: int
    #: 本次**真的**从多少个账本里摘掉了这个会话——直接取 `detach_session` 的返回值
    #: （它修剪的是原始账本）。正常 0/1；账本里重复收录同一 id 时会 >1。
    detached_from_projects: int


# ── SessionService ───────────────────────────────────────────────────


@runtime_checkable
class RecoveryStoreBundle(Protocol):
    """恢复子系统 Store 束的**领域端口**（#248 R2；用户裁决 2026-09-22）。

    本层只把束转交给 `build_runtime`，所以端口只声明装配层真正读到的四个成员
    （`assembly.build_runtime` / `initialize_stores` 读 `stores.operation_ledger`、
    `.checkpoint_store`、`.session_meta_store`、`.workspace_index`），**不复制**
    组合层的具体类型：组合根造真实束（`assembly.RecoveryStores`），领域只认形状。
    结构兼容由 `tests/session/test_service_collaborators.py` 的两条用例钉住
    （成员改名即红，且 `service.py` 不得再 import 组合层类型）。
    """

    operation_ledger: OperationLedger
    checkpoint_store: CheckpointStore
    session_meta_store: SessionMetaStore
    workspace_index: WorkspaceIndex | None


@runtime_checkable
class SessionDeclarationValidator(Protocol):
    """`#564` 裁决 (a)：session 请求声明注册名校验的**领域端口**。

    判据需要**根 registry**（树级语义），而名字集的计算是组合层
    （`assembly.root_registry_tool_names`，零副作用投影）的事——领域层 import
    组合层类型会被 import 边界守卫（`tests/session/test_service_collaborators.py`）
    拦下，所以同 `RecoveryStoreBundle` 一样由组合根注入实现
    （`web/app.py::session_service` 唯一适配点）。实现方用与 `build_runtime`
    **同源**的名字集计算（一致性由 `tests/test_assembly_root_registry_names.py`
    三方对账钉住；**不得**改回完整 `_build_tooling`——那会构造 sandbox 并在
    归属对账前 mkdir workspace，审查 P2-1），内部走
    `validate_tool_call_limits_registered(..., scope="session")`，坏名抛
    `BudgetRejection`（422）。

    调用时机：resume 通道 eager CAS **之前**（先于任何账行写入；`_ensure_stores`
    的幂等建表不算会话工作）——坏名永不触碰账行（修复前 merge-only 的 CAS 先
    并入坏名再 422，一次打错的请求把会话毒成不可恢复态）。未注入（直构
    `SessionService` 的调用方）⇒ 跳过前置校验，由 build_runtime 的声明 422
    兜底；web / CLI 两条组合根路径都已注入。
    """

    async def __call__(
        self,
        limits: SessionLimits,
        *,
        session_id: str,
        workspace: Path,
        agent_profile: str | None,
        include_constraint_resolution_tool: bool = True,
    ) -> None: ...


_CONSTRAINT_INPUT_CHOICES = frozenset(
    {"replace_persistently", "current_task_only", "keep_existing", "custom"}
)


def _pending_user_input_request(
    events: list[SessionEvent], *, run_id: str,
) -> SessionEvent | None:
    """某 run 上最新未答复的 `USER_INPUT_REQUESTED`。

    #1220 复审 B1：扫描逻辑收口到 `ask_user_timeout.pending_input_request`（超时守卫与
    409 闸门共用同一份），此处只做转发，不再各写一遍。
    """
    return pending_input_request(events, run_id=run_id)


def _latest_pending_user_input_request(
    events: list[SessionEvent],
) -> SessionEvent | None:
    """最新逻辑 run 上未答复的用户输入请求（run 已终态 ⇒ `None`）。"""
    return latest_pending_input_request(events)


def _pending_user_input_conflict_message(
    request: SessionEvent, *, resume_action: str,
) -> str:
    """待回答用户输入阻塞新任务时的 409 文案——按 ``data.kind`` 显式分流（#1223/#1283）。

    约束澄清（``protected_fact_conflict``）与通用提问（``ask_user``）共用同一道闸门
    （:func:`_latest_pending_user_input_request`），但语义不同：前者是长期约束冲突的
    窄场景，后者是通用提问。文案写死「约束澄清」会把通用提问误报成约束冲突，把用户
    引去处理一个并不存在的冲突。

    分流是**允许清单**，三个具名分支（约束澄清 / 计划审批 / 通用提问）：只有明确
    命中才走专用原句；未来新增的 kind、以及缺 ``kind`` 的历史事件一律走中性句——
    缺字段时「不说假话」优先于「猜它是约束澄清」。动词与前端 composer 锁定提示
    逐分支统一：通用提问 =「回答」（#1223/#1283），计划审批 =「裁决」（#1356，
    前端 ``Composer.tsx`` 的 ``请先裁决当前计划``）；约束澄清原句按 #1223 冻结
    （仍说「提交答案」），不随本票改动。
    """
    kind = request.data.get("kind")
    if kind == "protected_fact_conflict":
        return f"当前有待回答的约束澄清；请先提交答案，{resume_action}"
    if kind == "plan_approval":
        return f"当前有待裁决的计划；请先裁决该计划，{resume_action}"
    return f"当前有待回答的提问；请先回答该提问，{resume_action}"


#1283 复审 P4：``resume_and_launch`` 的快路径与锁内复查是**同一动作**（新任务续聊），
# 动作子句提为共享常量——两处曾各写字面量，同一次审查里就漂移出两种尾句；竞态
# 窗口（快路径读完后、拿锁前出现待答请求）难以构造测试，常量让单点漂移在结构上
# 不可能，而非靠测试兜底。
_RESUME_NEW_TASK_ACTION = "再启动新任务"


def _raise_if_pending_user_input(
    events: list[SessionEvent], *, resume_action: str,
) -> None:
    """有未答复的用户输入 ⇒ 以 409（``BudgetConflict``）拒绝新任务，零副作用。

    ``resume_and_launch`` 的两道闸门（锁前快路径 + 锁内复查）与 ``send_message``
    共用这一处，``resume_action`` 只决定文案尾句；扫描与文案分流各自只有一份，
    避免下次新增入口时漏改或传错参数。
    """
    pending = _latest_pending_user_input_request(events)
    if pending is not None:
        raise BudgetConflict(
            _pending_user_input_conflict_message(pending, resume_action=resume_action)
        )


def pending_user_input_pause(
    events: list[SessionEvent], *, run_id: str,
) -> PausedRun | None:
    """从事件流合成「pending user input」的 run/paused 事实（#1539 转正公开）。

    合成口径只有这一份：恢复链（service 内部两处）与 Web 启动重建
    （ask_user_timeout_driver 的回退段）共用；已有暂停/终态事实时返回 None。
    """
    if latest_run_id(events) != run_id:
        return None
    state = derive_run_budget(events, run_id)
    if state.paused is not None or state.terminal_type is not None:
        return None
    request = _pending_user_input_request(events, run_id=run_id)
    if request is None:
        return None
    request_id = request.data["request_id"]
    continuation = deterministic_continuation(
        events=events, run_id=run_id, trigger_dimension=TRIGGER_USER_INPUT,
        limits=state.limits, consumed=state.consumed,
        reason=REASON_USER_INPUT, input_request_id=request_id,
    )
    return PausedRun(
        run_id=run_id, pause_seq=request.seq, step_id=request.step_id,
        reason=REASON_USER_INPUT, trigger_dimension=TRIGGER_USER_INPUT,
        version=state.version, consumed=state.consumed, limits=state.limits,
        local_fuse=None, continuation=continuation,
        closeout_source=CLOSEOUT_DETERMINISTIC,
        resume_requirements=(), turn_index=state.turn_index,
        input_request_id=request_id,
    )


#: 单题被跳过（留空）时在该题渲染行里的占位文案。
_ASK_SKIPPED_ANSWER = "（跳过）"

#: `plan_approval` 的三决策（与 `web/app.py::InputRequestAnswer.decision` 同值域）。
_PLAN_DECISIONS = ("approve", "revise", "reject")

#: 用户反馈（修改意见 / 拒绝理由）上限，对齐 `custom_text` 的量级。
_PLAN_FEEDBACK_MAX_CHARS = 100_000


def _plan_approval_input_answer_data(
    events: list[SessionEvent], *, request_id: str,
    request: SessionEvent, answer: Mapping[str, Any],
) -> tuple[dict[str, Any] | None, bool]:
    """归一 `plan_approval` 的裁决：批准 / 要求修改 / 拒绝。

    **无副作用**：本函数在一次恢复里会被调用三次（阶段一校验、恢复后复校、落盘前），
    任何写操作都会被放大成重复事件。切档（批准 ⇒ `workflow/mode-changed(normal)`）
    因此落在 `_commit_paused_resume` 的落盘点，由那里保证 seq 严格早于恢复 run 的
    任何事件（AC6）——**不是**在这里。
    """
    decision = answer.get("decision")
    if decision not in _PLAN_DECISIONS:
        raise BudgetRejection("input_request.decision 必须是 approve / revise / reject")
    if set(answer) - {"request_id", "decision", "feedback"}:
        raise BudgetRejection("input_request 包含不支持的字段")
    feedback = answer.get("feedback")
    if feedback is not None:
        if not isinstance(feedback, str) or not feedback.strip():
            raise BudgetRejection("input_request.feedback 必须是非空文本")
        if len(feedback) > _PLAN_FEEDBACK_MAX_CHARS:
            raise BudgetRejection("input_request.feedback 必须是 1 至 100000 字符")
        # 批准不带意见：静默丢弃用户写下的字比拒绝更糟（同 `extra="forbid"` 的取向）。
        if decision == "approve":
            raise BudgetRejection("批准形态不接受 feedback")

    artifact_id = request.data.get("artifact_id")
    artifact_ref = artifact_id if isinstance(artifact_id, str) and artifact_id else ""
    if decision == "approve":
        # 计划正文已落 artifact（内容寻址）：批准消息带引用，模型按引用回读而非复述
        # 正文——正文不必在上下文里再灌一遍。
        content = "计划已批准，现在开始执行。"
        if artifact_ref:
            # #1356 审查 P2-1：**不点名**读回工具——名字由 `select_artifact_store`
            # 按后端决定（S3 ⇒ `inspect_artifact`，MinIO/Local ⇒ `read_artifact`），
            # 领域层拿不到装配期的选择结果；写死一个会在默认 Local 档指路到不在册
            # 的工具（模型多一轮 tool-not-found 自纠错）。名字的单一来源在装配期
            # 的 `assembly.py`（`selection.read_tool(...)`），模型从工具清单里读。
            content += f"（计划全文：artifact {artifact_ref}，用当前可用的 artifact 读取工具回读）"
    elif decision == "revise":
        content = (
            f"用户要求修改计划，反馈原文：\n\n{feedback}\n\n"
            "按反馈修订后重新调用 submit_plan。"
            if feedback is not None else
            "用户要求修改计划（未附具体意见）。按你的判断修订后重新调用 submit_plan。"
        )
    else:
        content = (
            f"用户拒绝了该计划：{feedback}。请重新调研或提出不同方案。"
            if feedback is not None else
            "用户拒绝了该计划（未附理由）。请重新调研或提出不同方案。"
        )

    normalized_answer: dict[str, Any] = {
        "request_id": request_id,
        "decision": decision,
    }
    if feedback is not None:
        normalized_answer["feedback"] = feedback
    if _user_input_answer_already_recorded(
        events, request_id=request_id, normalized_answer=normalized_answer,
    ):
        return None, True
    return {
        "content": content,
        "input_request_id": request_id,
        "input_request_answer": normalized_answer,
    }, False


def _user_input_answer_already_recorded(
    events: list[SessionEvent], *, request_id: str, normalized_answer: dict[str, Any],
) -> bool:
    """同一 request_id 是否已落过等价的回答（幂等重放 → True，冲突 → 抛 409）。"""
    existing = [
        event for event in events
        if event.type == USER_MESSAGE and event.data.get("input_request_id") == request_id
    ]
    if not existing:
        return False
    if len(existing) == 1 and existing[0].data.get("input_request_answer") == normalized_answer:
        return True
    raise BudgetConflict("该用户输入请求已用不同回答处理")


def _ask_user_skip_message(question_texts: list[str]) -> str:
    """整卡跳过时注入用户消息（#1204 用户裁决口径，N=1 时只写原文）。"""
    first = question_texts[0]
    if len(question_texts) == 1:
        return f"用户跳过了提问（共 1 题：{first}）"
    return f"用户跳过了提问（共 {len(question_texts)} 题：{first} 等）"


def _ask_user_input_answer_data(
    events: list[SessionEvent], *, request_id: str,
    request: SessionEvent, answer: Mapping[str, Any],
    ask_user_timeout_seconds: int,
) -> tuple[dict[str, Any] | None, bool]:
    """归一 `ask_user` 的通用 `input_request`：每题 `answer` 或为答案、或为 null（跳过）。

    `answer` 结构（#1204 用户裁决）：`{request_id, questions: [{question, answer:
    {label, custom_text?} | null}]}`；`answer=null` 即该题被跳过/留空，整卡跳过 =
    全部 null。另有一个 `{request_id, timeout: true}` 形态：超时到点时由运行方提交，
    只注入"用户可能不在"的系统消息、**不写任何 answer**（用户裁决：超时不替选）。
    """
    if answer.get("timeout") is True:
        if set(answer) != {"request_id", "timeout"}:
            raise BudgetRejection("timeout 形态的 input_request 不接受其它字段")
        normalized_timeout: dict[str, Any] = {
            "request_id": request_id,
            "timeout": True,
        }
        if _user_input_answer_already_recorded(
            events, request_id=request_id, normalized_answer=normalized_timeout,
        ):
            return None, True
        return {
            # #1284 P2-2：注入消息读**请求载荷快照**（`timeout_seconds` /
            # `timeout_minutes`），不读活的 `self._settings`——配置改动并重启后，旧请求
            # 的卡片数字与这条消息必须仍是同一个数。只有 #1224 之前的旧事件回落到
            # `ask_user_timeout_seconds`（调用方传的当前配置）。
            "content": ask_user_timeout_message_for_minutes(
                ask_user_timeout_minutes_from_payload(
                    request.data, fallback_seconds=ask_user_timeout_seconds,
                )
            ),
            "input_request_id": request_id,
            "input_request_answer": normalized_timeout,
        }, False
    if set(answer) - {"request_id", "questions"}:
        raise BudgetRejection("input_request 包含不支持的字段")
    questions = request.data.get("questions")
    if not isinstance(questions, list) or not questions:
        raise BudgetConflict("提问请求缺少问题定义")
    submitted = answer.get("questions")
    if not isinstance(submitted, list) or len(submitted) != len(questions):
        raise BudgetRejection("input_request.questions 必须与提问逐题对应")

    normalized: list[dict[str, Any]] = []
    rendered: list[str] = []
    all_skipped = True
    for requested, item in zip(questions, submitted):
        text = requested.get("question") if isinstance(requested, dict) else None
        if not isinstance(text, str):
            raise BudgetConflict("提问请求的问题文本缺失")
        if not isinstance(item, dict) or set(item) - {"question", "answer"}:
            raise BudgetRejection("input_request.questions 项形状无效")
        if item.get("question") != text:
            raise BudgetRejection("input_request 的问题文本与提问不匹配")
        raw = item.get("answer")
        if raw is None:
            normalized.append({"question": text, "answer": None})
            rendered.append(f"- {text}：{_ASK_SKIPPED_ANSWER}")
            continue
        if not isinstance(raw, dict) or set(raw) - {"label", "custom_text"}:
            raise BudgetRejection("每题答案必须是选项标签或留空（跳过）")
        label = raw.get("label")
        custom_text = raw.get("custom_text")
        entry: dict[str, Any] = {}
        if isinstance(label, str) and label.strip():
            if len(label) > 100_000:
                raise BudgetRejection("选项标签必须是 1 至 100000 字符")
            entry["label"] = label
        elif isinstance(custom_text, str) and custom_text.strip():
            # 只填了自定义行、未点选项：以自定义文本作答。
            entry["label"] = custom_text.strip()
        else:
            raise BudgetRejection("每题答案必须选择一个选项或填写自定义文本")
        if custom_text is not None:
            if (
                not isinstance(custom_text, str)
                or not custom_text.strip()
                or len(custom_text) > 100_000
            ):
                raise BudgetRejection("自定义回复必须是 1 至 100000 字符的非空文本")
            entry["custom_text"] = custom_text
        all_skipped = False
        shown = entry["label"]
        # 审查 P3（#1222 只堵了精确相等）：两侧 strip 后判等，避免 custom_text 未 trim
        # （如 " x "）时与已 strip 的 label 语义相同却仍重复渲染"（补充：…）"。
        if (
            entry.get("custom_text")
            and entry["custom_text"].strip() != entry["label"].strip()
        ):
            shown = f"{shown}（补充：{entry['custom_text']}）"
        rendered.append(f"- {text}：{shown}")
        normalized.append({"question": text, "answer": entry})

    if all_skipped:
        content = _ask_user_skip_message(
            [q["question"] for q in questions]
        )
    else:
        content = "用户回答了提问：\n" + "\n".join(rendered)

    normalized_answer = {
        "request_id": request_id,
        "questions": normalized,
    }
    if _user_input_answer_already_recorded(
        events, request_id=request_id, normalized_answer=normalized_answer,
    ):
        return None, True
    return {
        "content": content,
        "input_request_id": request_id,
        "input_request_answer": normalized_answer,
    }, False


def _user_input_answer_data(
    events: list[SessionEvent], *, run_id: str, paused: PausedRun,
    answer: Mapping[str, Any] | None,
    ask_user_timeout_seconds: int,
) -> tuple[dict[str, Any] | None, bool]:
    """把恢复请求的 `input_request` 归一成待落盘的 `USER_MESSAGE` 数据。

    两种待回答请求共用同一条恢复通道（`resume_basis='user_input'`），按事件的
    `kind` 分流：`ask_user`（通用提问）走 `_ask_user_input_answer_data`，
    `protected_fact_conflict`（窄场景约束冲突）走下面这段原位逻辑。
    """
    if paused.reason != REASON_USER_INPUT:
        if answer is not None:
            raise BudgetConflict("本次暂停不接受 user_input 回答")
        return None, False
    if answer is None:
        raise BudgetRejection("user_input 暂停恢复必须提交 input_request 回答")
    request_id = answer.get("request_id")
    if not isinstance(request_id, str) or not request_id:
        raise BudgetRejection("input_request 的 request_id 无效")
    if paused.input_request_id != request_id:
        raise BudgetConflict("input_request_id 与当前暂停的 run 不匹配")

    requests = [
        event for event in events
        if event.type == USER_INPUT_REQUESTED
        and event.run_id == run_id
        and event.data.get("request_id") == request_id
    ]
    if len(requests) != 1:
        raise BudgetConflict("未找到唯一匹配的持久化用户输入请求")
    request = requests[0]
    if request.data.get("kind") == "ask_user":
        return _ask_user_input_answer_data(
            events, request_id=request_id, request=request,
            answer=answer, ask_user_timeout_seconds=ask_user_timeout_seconds,
        )
    if request.data.get("kind") == "plan_approval":
        return _plan_approval_input_answer_data(
            events, request_id=request_id, request=request, answer=answer,
        )
    if request.data.get("kind") != "protected_fact_conflict":
        raise BudgetConflict("当前用户输入请求类型不支持此恢复流程")

    # ── 窄场景：长期约束冲突（`protected_fact_conflict`）──────────────────
    if answer.get("timeout") is True:
        if set(answer) != {"request_id", "timeout"}:
            raise BudgetRejection("timeout 形态的 input_request 不接受其它字段")
        normalized_timeout = {"request_id": request_id, "timeout": True}
        if _user_input_answer_already_recorded(
            events, request_id=request_id, normalized_answer=normalized_timeout,
        ):
            return None, True
        return {
            "content": (
                "用户未及时回应约束冲突；该冲突仍未解决，未选择或授权任何选项。"
                "停止受冲突影响的工作，不得采用候选值或旧值绕过冲突；"
                "向用户说明未解决状态并等待处理。"
            ),
            "input_request_id": request_id,
            "input_request_answer": normalized_timeout,
        }, False
    if set(answer) - {"request_id", "choice", "custom_text"}:
        raise BudgetRejection("input_request 包含不支持的字段")
    choice = answer.get("choice")
    custom_text = answer.get("custom_text")
    if not isinstance(choice, str) or choice not in _CONSTRAINT_INPUT_CHOICES:
        raise BudgetRejection("input_request 的 request_id 或 choice 无效")
    if choice == "custom":
        if not isinstance(custom_text, str) or not custom_text.strip() or len(custom_text) > 100_000:
            raise BudgetRejection("自定义回复必须是 1 至 100000 字符的非空文本")
    elif custom_text is not None:
        raise BudgetRejection("仅 custom 选项可以携带 custom_text")

    source_id = request.data.get("source_event_id")
    source_seq = request.data.get("source_event_seq")
    fact_id = request.data.get("fact_id")
    candidate = request.data.get("candidate")
    old_value = request.data.get("old_value")
    source = next(
        (event for event in events if event.event_id == source_id), None,
    )
    if (
        source is None or source.seq != source_seq
        or not is_direct_user_input_event(events, source.event_id)
        or not isinstance(candidate, str)
        or not isinstance(source.data.get("content"), str)
        or candidate not in source.data["content"]
    ):
        raise BudgetConflict("澄清请求引用的用户原文已不再有效")
    normalized_answer: dict[str, Any] = {"request_id": request_id, "choice": choice}
    if choice == "custom":
        normalized_answer["custom_text"] = custom_text
    if _user_input_answer_already_recorded(
        events, request_id=request_id, normalized_answer=normalized_answer,
    ):
        return None, True

    fact = next(
        (item for item in derive_protected_facts(events) if item.fact_id == fact_id),
        None,
    )
    if (
        fact is None or fact.type != "constraint" or fact.status != "active"
        or fact.value != old_value
    ):
        raise BudgetConflict("澄清请求引用的旧约束已不再生效")

    if choice == "replace_persistently":
        content = f"用户确认永久替换旧约束。新约束原文：{candidate}"
        annotations = validate_user_protected_fact_annotations(
            content,
            [{
                "fact_type": "constraint", "value": candidate,
                "supersedes_fact_id": fact_id,
            }],
        )
    elif choice == "current_task_only":
        content = f"用户选择仅在当前任务采用此约束：{candidate}"
        annotations = []
    elif choice == "keep_existing":
        content = f"用户选择保留旧约束并忽略本次冲突要求：{candidate}"
        annotations = []
    else:
        content = custom_text
        annotations = []
    data: dict[str, Any] = {
        "content": content,
        "input_request_id": request_id,
        "input_request_answer": normalized_answer,
    }
    if annotations:
        data["protected_facts"] = annotations
    return data, False
@runtime_checkable
class RegisteredToolNamesProvider(Protocol):
    """`#616` 根 registry 名字集的**领域端口**（判据 = 根 registry 的树级语义）。

    返回某会话视角下**根 registry** 当前注册的工具名集合；陈旧账行名的判定
    （`session_budgets.tool_call_limits` 的键 ∉ 本集合）依赖它。名字集的计算是
    组合层的事（`assembly.root_registry_tool_names`，零副作用投影；与
    `build_runtime` 同源，一致性由 `tests/test_assembly_root_registry_names.py`
    三方对账钉住）——领域层 import 组合层类型会被 import 边界守卫
    （`tests/session/test_service_collaborators.py`）拦下，所以同
    `SessionDeclarationValidator` 一样由组合根注入实现
    （`web/app.py::session_service` 唯一适配点）。

    **不得**改回完整 `_build_tooling`——那会构造 sandbox 并在归属对账前 mkdir
    workspace（审查 P2-1）。

    名称集按 Issue #1503 Q2 A 使用完整根工具口径，必须覆盖任一入口 validator
    接受的根工具，避免把合法 ceiling 判成 stale。

    未注入（直构 `SessionService` 的调用方）⇒ 清除通道 **fail-closed**：拿空名字集
    去算会把**全部** ceiling 误判为陈旧并清空，所以调用方必须显式注入。
    """

    async def __call__(self, session_id: str) -> frozenset[str]: ...


@runtime_checkable
class ToolReconcileInfoProvider(Protocol):
    """恢复裁决呈现元数据的**领域端口**（#357 W-13 契约 1/6/7）。

    返回某会话视角下根 registry 的 ``tool_name → ToolReconcileInfo`` 投影；
    ``_reconcile_pending`` 据它为 409 载荷产出只读展示字段
    （``default_action/risk_level/probe``）。计算是组合层的事
    （``assembly.root_registry_reconcile_info``，零副作用投影、与
    ``root_registry_tool_names`` 逐分支同构，一致性由
    ``tests/test_assembly_root_registry_names.py`` 同型对账钉住），同
    ``RegisteredToolNamesProvider`` 一样由组合根注入实现
    （``web/app.py::session_service`` 唯一适配点）。

    未注入（直构 ``SessionService`` 的调用方）⇒ 展示字段 **fail-closed**：
    未知工具按"高风险不可核验"呈现（DEFER/high + verifiable=false），
    绝不把未知工具渲染成可安全重试（不变量 #14 同向）。
    """

    async def __call__(self, session_id: str) -> dict[str, ToolReconcileInfo]: ...


# ── 证据保留 / 清理（#368 W-24）模块级助手 ──────────────────────────────

#: blocked 原因的优先级（高者胜）：未决 Operation > fork 子会话引用 > 非出生证明的
#: tool/result 活引用 > 新鲜证据引用。
#: ``birth_certificate`` / ``evidence_stale`` **不在**此列——它们是"删掉会失去什么"的
#: 告知，不阻断删除（#368 独立审查 P0-1：出生证明不是活引用）。
_CLEANUP_BLOCK_PRIORITY = (
    "unreconciled_operation",
    "fork_child_reference",
    "referenced",
    "evidence",
)


def _blocking_reason(info: dict | None) -> str | None:
    """可达集条目 → 阻断原因；None 表示可清理。

    阻断集**只留真正的活引用**（#368 独立审查 P0-1）：未决 Operation、fork 子会话
    引用、非出生证明的活引用（``referenced``：其他 tool/result，#1041 起还含
    `context/compaction_failed.artifact_ref` 的 raw 恢复快照）、以及 freshness 未
    stale 的证据引用（``evidence``）。artifact 自身的 creation 事件与产生它的那条
    tool/result 是"出生证明"（``birth_certificate``），stale 证据是 ``evidence_stale``
    ——两者都不阻断，只在 ``referenced_by`` 里如实告知用户"删掉会失去什么"。
    """
    if not info:
        return None
    reasons = info.get("reasons") or set()
    for reason in _CLEANUP_BLOCK_PRIORITY:
        if reason in reasons:
            return reason
    return None


def _tool_result_artifact_ref(content: object) -> str | None:
    """tool/result 的 ``content``（ToolResult JSON 文本）里读 ``artifact_ref``。"""
    if not isinstance(content, str):
        return None
    try:
        parsed = json.loads(content)
    except (ValueError, TypeError):
        return None
    if not isinstance(parsed, dict):
        return None
    ref = parsed.get("artifact_ref")
    return ref if isinstance(ref, str) and ref else None


def _artifact_refs_in_event(event: SessionEvent) -> list[tuple[str, str]]:
    """一条事件里的 (artifact_ref, 定位标签) 列表（五类事件，见 #368 票面 + #1041）。"""
    data = event.data if isinstance(event.data, dict) else {}
    if event.type == EVIDENCE_RECORDED:
        ref = data.get("artifact_ref")
        if isinstance(ref, str) and ref:
            return [
                (ref, f"evidence:{data.get('criterion_id')}/{data.get('evidence_id')}")
            ]
    elif event.type in (ARTIFACT_CREATED, ARTIFACT_EXTERNALIZED):
        ref = data.get("artifact_id")
        if isinstance(ref, str) and ref:
            return [(ref, f"event:{event.seq}")]
    elif event.type == TOOL_RESULT:
        ref = data.get("artifact_ref")
        if not (isinstance(ref, str) and ref):
            ref = _tool_result_artifact_ref(data.get("content"))
        if isinstance(ref, str) and ref:
            return [(ref, f"tool_result:{data.get('tool_call_id')}")]
    elif event.type == CONTEXT_COMPACTION_FAILED:
        # #1041（spec 06 §8）：摘要失败保存的 raw artifact（独立恢复快照）只经
        # `store.save` 落盘、**无** creation 事件，其 ref 只出现在本事件里——登记进
        # 引用注册表，使该快照进入可达集（否则会被清理预览当"未引用孤儿"误列、可被
        # 删除，审计快照丢失）。ref 缺失 / None（未落盘、不伪造）⇒ 不产出条目。
        ref = data.get("artifact_ref")
        if isinstance(ref, str) and ref:
            return [(ref, f"compaction_failed:{event.seq}")]
    return []


def _artifact_event_tool_call_ids(events: list[SessionEvent]) -> dict[str, str]:
    """ref → creation 事件里的 ``tool_call_id``（#1722；只收非空字符串）。

    归属的权威事实在事件（GLOSSARY ``artifact/created``：业务事实，replay/fork 都需要）；
    同 ref 多条 creation 事件时取**最后一条非空**值（内容寻址同 id 重建会产生新的
    creation 事件）。空 ``None`` / ``""``（如 ``multiagent`` 写入的 ``tool_call_id=""``）
    视同该事件无归属记录，留给调用方回落对象元数据；非 ``str`` 值（如 ``123``）同样
    视同无归属（判空依赖 ``isinstance(tcid, str)``）。

    与 :func:`_artifact_creation_seqs` 同源（同一事件集、同一过滤与 ``artifact_id``
    取值）：两条投影的扫描骨架刻意各写一份，但**口径必须一起改**——新增 creation
    事件类型、字段改名或 ref 校验规则变化时，两处同步修订，勿只改其一。
    """
    result: dict[str, str] = {}
    for event in events:
        if event.type not in (ARTIFACT_CREATED, ARTIFACT_EXTERNALIZED):
            continue
        data = event.data if isinstance(event.data, dict) else {}
        ref = data.get("artifact_id")
        tcid = data.get("tool_call_id")
        if isinstance(ref, str) and ref and isinstance(tcid, str) and tcid:
            result[ref] = tcid
    return result


def _artifact_creation_seqs(events: list[SessionEvent]) -> dict[str, int]:
    """ref → 该 ref **最后一次** ARTIFACT_CREATED/ARTIFACT_EXTERNALIZED 的 seq。

    #368 P3-1：LocalArtifactStore 内容寻址（``artifact_id = sha256(content)[:16]``），
    同内容重建得同 id。cleaned 记录携带清理时的会话代际后，用本表判别"清理之后是否
    又重建过同 id 原件"——重建会产生一条 seq 更大的 creation 事件。
    """
    seqs: dict[str, int] = {}
    for event in events:
        if event.type not in (ARTIFACT_CREATED, ARTIFACT_EXTERNALIZED):
            continue
        data = event.data if isinstance(event.data, dict) else {}
        ref = data.get("artifact_id")
        if isinstance(ref, str) and ref:
            seqs[ref] = event.seq
    return seqs


def _file_size(path: Path) -> int:
    """文件字节数；不存在 / 读不到 → 0（"不存在即 0"的诚实表达）。"""
    try:
        return path.stat().st_size
    except OSError:
        return 0


def _dir_size(path: Path) -> int:
    """目录递归字节数；不存在 → 0。"""
    if not path.is_dir():
        return 0
    return sum(_file_size(entry) for entry in path.rglob("*") if entry.is_file())


def _stat_stamp(path: Path) -> list[int] | None:
    """文件的 (size, mtime_ns)；不存在 → None。"""
    try:
        info = path.stat()
    except OSError:
        return None
    return [info.st_size, info.st_mtime_ns]


def _run_status_snapshot(run_manager: RunManager, session_id: str) -> str:
    """删除瞬间的运行状态标签（#1075 审计面）：`none` 或 `in-flight(<state>)`。

    划分以 `RunManager.is_busy` 为准——与硬删的准入守卫 ③ 同一口径（"活没干完的
    run"）。**不读 `_runs` 里有没有条目**：那条 ManagedRun 每会话终身保留（`_drive`
    的收尾注释），终态后仍在，会把刚跑完的会话误报成在途。在途时再按 `ManagedRun`
    的旗标补一个状态限定词，让日志能回答"删的那一刻它在跑、在暂停、还是在取消"。

    快照为尽力而为的瞬时值（best-effort）：is_busy 与 get_active 两次查表非原子，
    极端下可能把刚收尾的 run 记为 in-flight(settling)；仅影响观测面，不影响守卫。
    """
    if not run_manager.is_busy(session_id):
        return "none"
    run = run_manager.get_active(session_id)
    if run is None:
        # is_busy 为真但 get_active 为 None：terminal 已置位、task 未 done（收尾窗口）
        return "in-flight(settling)"
    if run.cancel_requested or run.reap_requested:
        return "in-flight(cancelling)"
    if run.paused:
        return "in-flight(paused)"
    return "in-flight(running)"


#: ``_apply_write_with_conflict_retry`` 的返回值类型：透传 callback 的领域结果
#: （``ModelChange`` / ``PermissionChange`` / ``TaskOutcome``）。
T = TypeVar("T")


class SessionService:
    """会话领域服务：统一 Web 传输层的 session 生命周期操作。

    构造契约是**本层拥有的显式 collaborators**（#248）：只包含实际被访问的成员，
    不再命名传输层的容器类型（`web.app` 里的那个 state 容器）——领域类型不指向
    传输层。适配（把容器成员搬进这些参数）由传输侧组合根
    `web/app.py::session_service()` 唯一一处负责。

    每个参数都是**真的在用**：字段清单与用途见
    `docs/adr/0040-session-service-explicit-collaborators.md`。
    """

    # #635（Task B 修正）：per-session 手动压缩在途防重（防 Web 连点 / CLI 并发穿过
    # `is_busy`）。**必须进程级共享**：`web/app.py::session_service()` 每个 HTTP 请求
    # 都新建一个 `SessionService`，实例字段在请求间不共享 ⇒ 连点第二次会拿到全新空
    # dict、防重失效（AC8 的"压缩已在进行中 → 409"跨请求不可达）。声明为类属性 =
    # 与 RunManager 的每会话锁同一寿命（进程内共享，不落盘）；读改写只做原地
    # set/pop（见 `compact_session_context` 的 finally），不会遮蔽共享字典。
    _compact_in_flight: ClassVar[dict[str, bool]] = {}

    # #1359 阶段 1：目标自动续跑的**进程内**授权集合（armed 的 session_id）。
    # 与 `_compact_in_flight` 同一条理由：`web/app.py::session_service()` 每请求新建
    # 一个 SessionService，实例字段跨请求不共享。**不落盘**（抄 dsh）：它描述"本进程
    # 是否允许自动续跑"，不是目标事实；进程重启 / `resume_and_launch` / `fork` 后为空。
    _goal_armed: ClassVar[set[str]] = set()

    # #1359 阶段 3 决策 b：显式 ``/goal resume`` 授予的**一轮**续跑额度
    # （进程内，不落盘，与 ``_goal_armed`` 同寿命）。非 danger 档下每轮终态都会
    # 撞审批闸门；没有这笔额度的话，resume 之后连一轮都跑不起来（刚置 active
    # 就被重新 park）。额度在 ``_maybe_queue_goal_round`` 决定入队时消费一次。
    _goal_resume_round_allowance: ClassVar[set[str]] = set()

    def __init__(
        self,
        *,
        store: JsonlSessionStore,
        run_manager: RunManager,
        settings: Settings,
        workspace_registry: WorkspaceRegistry,
        session_meta_store: SqliteSessionMetaStore,
        message_queues: MessageQueueManager,
        approval_queues: dict[str, PendingApprovalQueue],
        workspaces_root: Path,
        workspace_index: WorkspaceIndex | None,
        operation_ledger: SqliteOperationLedger,
        transport_ledger: SqliteTransportLedger,
        checkpoint_store: SqliteCheckpointStore,
        harness_db: Path,
        stores: RecoveryStoreBundle,
        ensure_stores: Callable[[], Awaitable[None]],
        get_wiring: Callable[[], Awaitable[tuple[CapabilityRegistry, CapabilityWiring]]],
        validate_session_declaration: SessionDeclarationValidator | None = None,
        budget_recovery_failed_sessions: set[str] | None = None,
        registered_tool_names: RegisteredToolNamesProvider | None = None,
        reconcile_info: ToolReconcileInfoProvider | None = None,
        # #1191（Phase 2）：项目/全局级约束的**独立规则层**存储（不碰 memory v2）。
        # None = 未装配（CLI / 单测缺省），相关端点与登记会响亮失败而不是静默丢件。
        scoped_constraint_store: ScopedConstraintStore | None = None,
    ) -> None:
        self._store = store
        self._run_manager = run_manager
        self._settings = settings
        self._workspace_registry = workspace_registry
        self._session_meta_store = session_meta_store
        self._message_queues = message_queues
        self._approval_queues = approval_queues
        self._workspaces_root = workspaces_root
        self._workspace_index = workspace_index
        self._operation_ledger = operation_ledger
        self._transport_ledger = transport_ledger
        self._checkpoint_store = checkpoint_store
        self._harness_db = harness_db
        self._stores = stores
        self._ensure_stores = ensure_stores
        self._get_wiring = get_wiring
        self._validate_session_declaration = validate_session_declaration
        self._budget_recovery_failed_sessions = (
            budget_recovery_failed_sessions
            if budget_recovery_failed_sessions is not None else set()
        )
        self._registered_tool_names = registered_tool_names
        self._reconcile_info = reconcile_info
        self._scoped_constraint_store = scoped_constraint_store

    # ── 属性透传（调用方可直接用 service.store 等）────────────────────

    @property
    def store(self) -> JsonlSessionStore:
        return self._store

    @property
    def run_manager(self) -> RunManager:
        return self._run_manager

    @property
    def approval_queues(self) -> dict[str, PendingApprovalQueue]:
        return self._approval_queues

    @property
    def workspaces_root(self) -> Path:
        return self._workspaces_root

    @property
    def settings(self):
        return self._settings

    @property
    def workspace_registry(self):
        return self._workspace_registry

    @property
    def session_meta_store(self):
        """Session 元信息存储（fork 需要写 child 的 provenance）。"""
        return self._session_meta_store

    # ── 只读操作 ─────────────────────────────────────────────────────

    async def list_sessions(
        self,
        *,
        workspace_id: str | None = None,
        include_archived: bool = False,
        limit: int | None = None,
        offset: int = 0,
        client_request_id: str | None = None,
    ) -> list[SessionSummaryStats]:
        """列出 session 摘要。

        - **默认**：全部会话，按**最近活动**倒序（既有契约不变；未分组会话照旧在列表里
          可见，AC5）。
        - **`workspace_id` 给出时**：只列该项目的会话，顺序 = **账本的手工序**
          （AC4——活动时间永不重排，否则用户手工拖过的顺序每次刷新就丢）；项目未注册
          → `WorkspaceNotFound`（404），**不**伪装成空列表。
        - **`client_request_id` 给出时（#1333）**：只列 SessionMeta 索引里与该关联值
          **精确匹配**的会话行（创建路径主动落行，见 `create_and_launch`）。这是
          认领关联查询的读取面——20s 差分窗口内「别的客户端/上一轮迟到」的会话
          结构上进不了候选。与 `workspace_id` 互斥由 HTTP 层强制（web 层 422）；
          服务层自身若两者同传，cid 分支优先（当前唯一调用方是 web 层，已挡）；
          多条命中原样全量返回（「不任意挑选」的 fail-closed 裁决在调用方）；
          无命中返回 `[]`。归档/分页参数同一条共享管线（认领场景传
          `include_archived=True`，新建会话不可能已归档）。
        - **`include_archived=False`（默认）**：#171 起**不返回**已归档会话；置 true 时
          照常返回（前端"显示已归档"开关用）。两条路径（默认列表 / 项目视图）用**同一
          规则**，避免"侧栏藏了、项目里还露着"。
        - **`limit` / `offset`（#516）**：分页窗口。切片发生在归档过滤**之后**（已归档
          的行不占 limit 预算，否则翻页出现"幽灵缺口"）、摘要扫描**之前**（每行摘要
          是一次磁盘扫描——缓存未命中时，limit=1 若扫全部会话就不是 O(1)）。
          `limit=None`（不传）保持全量语义，既有调用方零迁移。offset 越界 → 空列表
          （Python 切片语义）。

        每行回填 `workspace`（AC1/AC2）：未分组 → `None`，绝不伪造。项目归属只来自
        `WorkspaceIndex`（账本 ∩ header cwd），**不读** sandbox 的 `WorkspaceRegistry`
        映射表——那是沙箱生命周期记录，不是成员资格真源（#152 的交接约束）。

        `archived`（#171）来自 `session_meta`，与 `workspace` 一样是服务层回填：列表是
        **文件系统驱动**的（扫 `<root>/<sid>/events.jsonl`），归档标记在 DB ⇒ 必须 join
        两边，且 **`session_meta` 无该行一律视为未归档**（AC3 的口径要点）。

        直接返回领域 dataclass（`SessionSummaryStats` 自带 `session_id`），不拼一层
        只做形状复述、没有校验与行为的 dict 中转——列表行的字段因此在领域层就有带类型的
        唯一定义点。由调用方（`web/app.py`）映射为 API response model。
        """
        await self._ensure_stores()
        store = self._store
        index = self._workspace_index

        if client_request_id is not None:
            # #1333：关联查询——ids 来自 SessionMeta 索引（精确匹配，创建路径
            # 主动落行保证可查），随后与列表路径共用同一条投影管线（归档 join、
            # 摘要批量读、看板投影回填）。索引行先于可见 JSONL 存在的窗口由
            # 落点顺序排除（行在 Session.start 之后、launch 之前落）。
            metas = await self._session_meta_store.get_by_client_request_id(
                client_request_id
            )
            ids: list[str] = [meta.session_id for meta in metas]
            fixed_ref = None
            # None = 交给下方共享的窗口化回填（与默认列表同一管线，workspace 不缺行）。
            refs: dict[str, WorkspaceRef] | None = None
        elif workspace_id is not None:
            # `index.get()` 经 `_view → _visible_ids → _filter_visible → _read_header`
            # 真读每个账本候选的 `events.jsonl` 头部——该读取有意**不缓存**
            # （见 `WorkspaceIndex._read_header` 的 AC6 理由）。与下面的
            # `read_session_summary` 同理：同步磁盘 I/O 必须离开事件循环，否则一次
            # 列表请求就阻塞整个 asyncio loop（该处文档承诺"同步磁盘 I/O 仍走
            # to_thread 卸载"，本行必须与之一致）。
            workspace = (
                await anyio.to_thread.run_sync(index.get, workspace_id)
                if index is not None
                else None
            )
            if workspace is None:
                raise WorkspaceNotFound(f"workspace '{workspace_id}' not found")
            ids: list[str] = list(workspace.session_ids)
            fixed_ref = WorkspaceRef(id=workspace.id, title=workspace.title)
            refs: dict[str, WorkspaceRef] = {}
        else:
            # `limiter`（#516）：走列表专用限流器，让并发突发整批同拍到达 store 的
            # 单飞闸门（见 `_LIST_SYNC_LIMITER`）。
            ids = await anyio.to_thread.run_sync(
                store.list_session_ids, limiter=_LIST_SYNC_LIMITER
            )
            fixed_ref = None
            # refs 在切片之后构建（见下方 #516 注释）；此处先占位。
            refs: dict[str, WorkspaceRef] | None = None

        # #171：归档标记在 DB、列表在文件系统 ⇒ join 两边。一次 `list_all()` 建出
        # {已归档 id}（逐行 `get()` 是 O(行数) 次 DB 往返）；**无 meta 行的会话不在
        # 集合里** ⇒ 一律视为未归档（AC3）。过滤放在读摘要之前：已归档的行连日志头
        # 都不用读。`include_archived=True` 时不过滤，但每行仍带真值徽标。
        archived_ids = await self._archived_session_ids()
        if not include_archived:
            ids = [sid for sid in ids if sid not in archived_ids]

        # #516：切片先于摘要扫描（结构性 O(limit)，见 docstring）；归档过滤已先行，
        # 已归档的行不占 limit 预算。
        if limit is not None:
            ids = ids[offset : offset + limit]
        elif offset:
            ids = ids[offset:]

        # #516：refs 回填在切片之后——分页窗口只需要**被返回行**的项目归属。
        # 旧路径在切片前用 index.list() 建全量映射，要读每个账本候选的 header
        # （4000 会话 + 默认项目实测每请求秒级），limit=50 p95<1s 因此不可能达成。
        # 窗口化的 `workspace_refs_of_sessions` 只对窗口 id 判成员资格（header 读
        # 上限 = min(窗口, 候选数) × 项目数）；limit=None（全量）时窗口 = 全部 id，
        # 过滤候选集与旧全量路径相同，成本与结果逐字段一致。同步 I/O 走 run_sync
        # 卸载（与列表页其余磁盘读一致）。
        if refs is None:
            refs = (
                await anyio.to_thread.run_sync(
                    index.workspace_refs_of_sessions, ids, limiter=_LIST_SYNC_LIMITER
                )
                if index is not None
                else {}
            )

        summaries: list[SessionSummaryStats] = []
        # #516：批量读（一次 to_thread 卸载）——逐 id hop 在并发突发下被线程池
        # 排队放大延迟（100 并发 × 50 行 = 5000 次排队）。
        stats_list = await anyio.to_thread.run_sync(
            store.read_session_summaries, ids, limiter=_LIST_SYNC_LIMITER
        )
        # #752：零可解析事件的行不能直接丢弃——需区分"真空"（新会话/空文件）
        # 与"全坏"（有损坏行）。全坏是可观测的损坏状态，列表应包含并标记
        # `corrupted=True`（与 `recover` 的 409 诊断对齐），而不是静默消失。
        # 只对零事件行做完整性检查（非常见路径），批量一次 to_thread。
        zero_ids = [
            sid for sid, stats in zip(ids, stats_list)
            if stats is not None and stats.event_count == 0
        ]
        corrupt_ids: set[str] = set()
        if zero_ids:
            reports = await anyio.to_thread.run_sync(
                lambda: [store.read_events_report(sid) for sid in zero_ids],
                limiter=_LIST_SYNC_LIMITER,
            )
            for sid, (_, integrity) in zip(zero_ids, reports):
                if integrity.corrupt_lines:
                    corrupt_ids.add(sid)
        # 会被返回的行（`None` 与"真空会话"不占行）；后续摘要回填与投影回填共用。
        visible = [
            (sid, stats) for sid, stats in zip(ids, stats_list)
            if stats is not None
            and (stats.event_count > 0 or sid in corrupt_ids)
        ]
        # #1303 §3.3：看板四字段从投影缓存回填。只对**切片后且会被返回**的行取投影
        # （O(limit) 契约不变）；一次 to_thread 卸载 + 同一限流器，与摘要批量读同款。
        # `BoardProjectionStore.get` 三级读取：内存 → sidecar（零 read_events）→ 重放
        # 回填（缺 sidecar 的自愈路径，§3.4 允许一次）。
        projection_store = get_board_projection_store(store)
        projections = await anyio.to_thread.run_sync(
            lambda: [projection_store.get(sid) for sid, _ in visible],
            limiter=_LIST_SYNC_LIMITER,
        )
        for (sid, stats), projection in zip(visible, projections):
            backfill: dict[str, Any] = {
                "archived": sid in archived_ids,
                "corrupted": sid in corrupt_ids,
                "product_state": projection.product_state,
                "product_state_changed_at": projection.product_state_changed_at,
                "attention_kind": projection.attention_kind,
                "attention_summary": projection.attention_summary,
                "last_user_message": projection.last_user_message,
                "last_agent_message": projection.last_agent_message,
            }
            ref = fixed_ref if workspace_id is not None else refs.get(sid)
            if ref is not None:
                backfill["workspace"] = ref
            summaries.append(replace(stats, **backfill))
        return summaries

    async def _archived_session_ids(self) -> set[str]:
        """已归档的 session_id 集合（`session_meta.archived` 为真的行）。

        无 meta 行的会话**不在**集合里 ⇒ 视为未归档（AC3 的口径要点——`session_meta`
        行由 lineage/fork 懒补，不能假设"每个会话恒有一行"）。
        """
        metas = await self._session_meta_store.list_all()
        return {meta.session_id for meta in metas if meta.archived}

    async def get_events(
        self, session_id: str, *,
        after_seq: int | None = None,
        limit: int | None = None,
    ) -> list:
        """读取 session 的完整事件历史（只读，不 mutate）。

        用于前端刷新后重建视图（不变量 #22）；replay 等零副作用场景也用它。
        不调用 Session.resume（那会追加 session/resumed）。

        #752：零可解析事件时区分"真不存在"与"全坏"——前者 404，后者 409
        （`EventLogCorruptError`，与 `recover` 的诊断对齐）。404 会把"数据损坏，
        需要恢复"掩蔽成"没这个东西"，用户到不了恢复入口。

        有界窗口（#1526）：`after_seq` 只保留 seq **严格大于**它的事件
        （ADR-0016 §2.3 重连游标同一语义），`limit` 截取窗口前缀；两者皆 None
        ⇒ 既有全量语义（既有调用方零迁移）。窗口参数**不参与**存在性/损坏
        判定——404/409 永远判在全量读上，「切完为空」返回 `[]` 而不是 404
        （分页到头的正常页）。磁盘序 = seq 序（写锁内追加），前缀切片即
        按序页。
        """
        self._validate_session_id(session_id)
        events, integrity = await anyio.to_thread.run_sync(
            self._store.read_events_report, session_id
        )
        if not events and not integrity.corrupt_lines:
            raise SessionNotFound(f"session '{session_id}' not found")
        # 全坏日志（零可解析事件 + 有损坏行）：抛 409 而非误导性 404。
        self._raise_if_event_log_corrupt(session_id, integrity)
        if after_seq is not None:
            events = [event for event in events if event.seq > after_seq]
        if limit is not None:
            events = events[:limit]
        return events

    async def budget_projection(self, session_id: str) -> dict[str, Any]:
        """run 账本的只读投影（`#313` T5，`11 §6.1`）。**只读**：不启动 run、不写事件。

        与 `/events` 的分工：那里给"发生了什么"（append-only 事实流），这里给
        "现在账本长什么样"（四维 ceilings / consumed / remaining / 可执行性 + 暂停
        时的原因与 continuation）。两份读数同源——都从事件派生（`derive_run_budget`），
        所以刷新 / replay 后一致（AC-8）；本方法不缓存、也不持有第二份计数器。

        `local_fuse` 只在两处可得：暂停快照里（历史的生效值）与**在途** run 的
        runtime 上（当前的生效值）。都没有时**缺席**——它是"生效配置"，从事件流
        重建不出来（`run/started` 只记了 run 作用域的 ceiling），缺席比编一个数诚实。

        `reconcile_pending`（`#315`）是这里**唯一**读 Operation Ledger 的一处：账本欠账
        不在事件流里（`run/paused` 只说"停了"，`operation/reconcile-required` 只说"要点
        名"，两者都不给出"现在还没结清"这个**当前态**）。判据与恢复闸门同一把尺子
        （`_unreconciled_tool_calls`）——投影说"要 reconcile"、恢复却放行，或者反过来，
        都是同一份事实的两套口径。

        `session` 段（`#318`）：session 作用域账行的读数（limits / consumed /
        remaining / version）。它**不**从事件流派生——账的真源是 durable 的
        `session_budgets` 行（`02 §5.1`：跨 run 聚合，事件流里没有也不该有第二份），
        投影读账行与恢复/暂停读同一行。行不存在（会话还没跑过任何 step）⇒ 整段
        **缺席**：没有账与"账是空的"是两件事。
        """
        events = await self.get_events(session_id)
        run_id = latest_run_id(events)
        if run_id is None:
            state = RunBudgetState(
                run_id=None, version=1, limits=RunLimits(), consumed=BudgetConsumed(),
                paused=None, terminal_type=None,
            )
        else:
            state = derive_run_budget(events, run_id)
        local_fuse = state.paused.local_fuse if state.paused is not None else None
        if local_fuse is None:
            active = self._run_manager.get_active(session_id)
            runtime = active.runtime if active is not None else None
            if runtime is not None:
                local_fuse = LocalFuse(
                    max_agent_turns=runtime.max_agent_turns,
                    source=runtime.local_fuse_source,
                )
        await self._ensure_stores()
        session_snapshot = await self._stores.delegation_tree_ledger.get_session_budget(
            session_budget_key(events, session_id=session_id)
        )
        return project_budget(
            state,
            accounting=HARNESS_MODEL_ACCOUNTING,
            local_fuse=local_fuse,
            session=session_snapshot,
            reconcile_pending=await self._unreconciled_tool_calls(session_id),
        )

    async def _unreconciled_tool_calls(self, session_id: str) -> list[str]:
        """账本上**仍欠对账**的 tool_call_id（`#315`；只读）。

        判据是 `storage.needs_reconcile`——RUNNING / UNKNOWN / NEED_RECONCILE 三态，
        外加"已判成功但带未证标记"的行（那种行的语义是"结果写了、副作用仍无法证明"，
        同样要点名）。PENDING **不**算：`07 §6` 说得很直白——PENDING 可证明"没开始"，
        重跑它不越过安全边界。

        与事件侧的 `detect_dangling` 是**互补**的两把尺子，不是重复实现：悬空看"有没有
        tool/result 事件"，这里看"账本怎么说"。deadline 到点收尾的在途调用同时是
        "已有 result 事件"+"账本 UNKNOWN"，只有这把尺子量得到。

        `_ensure_stores()` 与 `recover()` / `scan_interrupted()` 同一条纪律：账本表要先
        建出来（惰性、幂等），否则首次请求读到的是"表不存在"而不是"没有欠账"。
        """
        await self._ensure_stores()
        operations = await self._operation_ledger.list_for_session(session_id)
        events = await anyio.to_thread.run_sync(
            self._store.read_events, session_id,
        )
        answered = {
            event.data.get("input_request_id")
            for event in events
            if event.type == USER_MESSAGE
            and isinstance(event.data.get("input_request_id"), str)
        }
        recoverable_constraint_calls = {
            event.data.get("tool_call_id")
            for event in events
            if event.type == USER_INPUT_REQUESTED
            and isinstance(event.data.get("request_id"), str)
            and event.data["request_id"] not in answered
            and isinstance(event.data.get("tool_call_id"), str)
            and event.data["tool_call_id"]
        }
        return [
            operation.tool_call_id
            for operation in operations
            if needs_reconcile(operation)
            and not (
                operation.state is OperationState.RUNNING
                and operation.tool_name in USER_INPUT_TOOL_NAMES
                and operation.tool_call_id in recoverable_constraint_calls
            )
        ]

    async def _has_unreconciled_operations(self, session_id: str) -> bool:
        """恢复前置判据（`#315`）：账本上是否还有未结清的副作用。"""
        await self._ensure_stores()
        return any(
            needs_reconcile(operation)
            for operation in await self._operation_ledger.list_for_session(session_id)
        )

    async def has_session(self, session_id: str) -> bool:
        """检查 session 是否存在（用于 cancel/approve 等 404 前置校验）。

        #752："存在"指磁盘上有该会话（即使事件日志全坏），不是"有可解析事件"。
        全坏会话返回 True——调用方据此区分 404（真不存在）与 409（损坏）。
        """
        self._validate_session_id(session_id)
        events, integrity = await anyio.to_thread.run_sync(
            self._store.read_events_report, session_id
        )
        return bool(events) or bool(integrity.corrupt_lines)

    # ── 启动 + 运行 ──────────────────────────────────────────────────

    async def create_and_launch(
        self,
        *,
        task: str,
        # #1359 阶段 2：创建即定义时的结构化验收清单（形状校验走
        # `apply_task_definition` 的写侧规则，本层不复制第二套）。
        criteria: object = None,
        workspace_name: str | None = None,
        cwd: str | None = None,
        local_max_agent_turns: int | None = None,
        permission_mode: PermissionPolicy = PermissionPolicy.WORKSPACE_WRITE,
        permission_mode_explicit: bool = False,
        auto_approve_explicit: bool = False,
        # #358 / W-14（D2 默认翻转）：缺省从 True 改为 False——两个字段都缺省时
        # 落到 workspace-write + ask（读免问、写/Bash 逐次问）。显式 auto_approve=true
        # 仍走 auto-approve（向后兼容）；显式 false → interactive（#423）。
        auto_approve: bool = False,
        amend: AmendOptions | None = None,
        launch: bool = True,
        # #1193：创建时声明的初始工作流档（plan 档 = 只读计划模式）。**在
        # RunManager.launch 之前**落盘——mode 是 run 的初始条件，不是事后
        # 补丁；否则 run task 可能先于该事件到达工具执行点（先 launch 后切
        # mode 的竞态，写工具在 NORMAL 档下放行）。None = 不写（既有行为
        # 逐字不变）。
        workflow_mode: WorkflowMode | None = None,
        remember_as_procedural_rule: bool = False,
        run_max_agent_turns_total: int | None = None,
        run_max_model_requests: int | None = None,
        run_max_total_tokens: int | None = None,
        run_max_cost_usd: Decimal | str | float | None = None,
        run_deadline_at: Any = None,
        run_tool_call_limits: Mapping[str, Any] | None = None,
        session_max_agent_turns_total: int | None = None,
        session_max_model_requests: int | None = None,
        session_max_total_tokens: int | None = None,
        session_max_cost_usd: Decimal | str | float | None = None,
        session_deadline_at: Any = None,
        session_tool_call_limits: Mapping[str, Any] | None = None,
        session_max_delegations: int | None = None,
        # #363 / W-19：显式选择的 sandbox 后端（"local" | "docker"）；None ⇒
        # 部署默认（`default_backend_for_platform`，自 #1644 起恒为 local，含
        # Windows）。**显式**选 docker 且不可用时 registry.create 抛
        # SandboxUnavailableError（fail-fast，零副作用），绝不静默回落。
        sandbox_backend: str | None = None,
        # #1296：调度器在持久 dispatch intent 里预分配的 Session ID。只供内部
        # 幂等恢复使用；请求入口不暴露此参数。复用已有 ID 必须先由调用方对账，
        # 这里再做 fail-closed 碰撞检查，避免把新规则接到旧会话上。
        session_id: str | None = None,
        # #1333（2026-10-20 已批准方案）：创建请求的关联值（前端每次 POST 生成
        # UUID v4）。非 None 时随创建**主动**落一行 SessionMeta（惰性行要等首次
        # checkpoint / fork / lineage，认领查询等不了）——认领查询按它精确匹配
        # 回本请求创建的会话。可选字段：旧客户端不带 = None，行为逐字不变。
        client_request_id: str | None = None,
    ) -> LaunchResult:
        """创建新 Session 并启动 run（原 POST /api/sessions 的领域逻辑）。

        返回 LaunchResult(session, run, subscriber)。调用方：
        - Web：消费 subscriber.queue 组装 SSE 流。
        - CLI：可 await run.task 或忽略（自有驱动路径）。

        `launch`（#204，默认 True ⇒ 既有行为逐字不变）：
        - True：创建 + 启动 run（现有路径）；
        - False：**只建会话**——session/started 与全部会话元数据照常落盘，
          但不调 RunManager.launch（无在途 run、无订阅者），返回束的
          run/subscriber 为 None。空会话入口（前端"在项目中新建任务"弹窗）
          与未来的空会话创建共用这一条路径，不再各自造。

        组装顺序（R6-6）：先建 workspace + runtime，最后才 Session.start 落盘，
        避免 runtime 组装失败时留下只含 session/started 的孤儿 session。

        local fuse（#308）：`local_max_agent_turns` 是 `budget.local.max_agent_turns`
        的请求声明，由 `agent.budget.resolve_local_fuse` 与 Deployment ceiling
        合成生效值
        （越权 ⇒ 422，`02 §5.1` / ADR-0044 D1/D8）。

        run 作用域（`#312` 建账本 / `#313` 扩到四维 / `#315` 加 deadline）：四个
        `run_max_*` 与 `run_deadline_at` 是本 run 的**绝对** ceiling（`budget.run.*`），
        落 `run/started.data.budget`——重启后投影要能重建同一个 ceiling（`03 §3.4`）。
        None = 该维度无 run 作用域 ceiling（**不是** 0）。形态非法或本链强制执行不了的
        维度（见 `_run_limits`）在此 422，零副作用。

        session 作用域（`#318`，`budget.session.*`）：`session_max_*` /
        `session_deadline_at` / `session_tool_call_limits` / `session_max_delegations`
        是**跨 run 持久**的会话账 ceiling。账的真源是 durable 的
        `session_budgets` 行（storage/delegation_tree，**唯一 owner**——事件流里不落
        第二份账），此处只解析声明（非法 422，零副作用）并把它作为 handle 的建行
        声明传入装配；`max_delegations` 未点名时沿用域默认 8（`10 §5.1`，由账本在
        首用委派时钉死，与是否显式配置无关）。恢复路径点名任一维 ⇒ CAS 更新
        （见 `resume_and_launch`）。

        `workspace_name` 与 `cwd` 二选一（ADR-0027）：
        - `workspace_name`（旧契约，逐字节不变）：单个目录名，目录在
          `workspaces_root` 下由 Harness **创建**；
        - `cwd`（#169 新增）：**已存在**的绝对目录，会话直接以它为操作目录
          （不创建、不复制），并自动注册为项目 + 归组。
        """
        if remember_as_procedural_rule and (not launch or not task.strip()):
            raise ValueError("remember_as_procedural_rule requires a launched non-blank user task")
        # #1359 阶段 2：criteria 的形态校验先于一切副作用（不建 workspace、不落
        # session/started）。`apply_task_definition` 在会话已落盘后才跑，那里失败
        # 只能跳过定义——客户端会以为验收项存了。规则单一来源 = task.py。
        criteria_error = validate_criteria(criteria)
        if criteria_error is not None:
            raise InvalidDecision(f"criteria 非法：{criteria_error}")
        from uuid import uuid4

        from agent_harness.model.config import ConfigError, ModelConfig

        # local fuse（#308）：解析先于一切副作用——被拒请求不建 workspace、不落任何
        # 事件，更不启动 model / tool / child（ADR-0044 D9）。
        fuse = resolve_local_fuse(
            deployment=self._settings.local_max_agent_turns,
            profile=_profile_turn_ceiling(amend),
            request=local_max_agent_turns,
        )
        # run 作用域 ceiling（`#313`）：与 fuse 同一条纪律——形态校验与可执行性判定
        # 都发生在任何副作用之前（不建 workspace、不落任何事件、不启动 model / tool /
        # child）。`_run_limits` 内部对不可强制的维度抛 422（见其 docstring）。
        run_limits = _run_limits(
            max_agent_turns_total=run_max_agent_turns_total,
            max_model_requests=run_max_model_requests,
            max_total_tokens=run_max_total_tokens,
            max_cost_usd=run_max_cost_usd,
            deadline_at=run_deadline_at,
            tool_call_limits=run_tool_call_limits,
        )
        # session 作用域 ceiling（`#318`）：与 run 作用域同一纪律——422 发生在任何
        # 副作用之前。真源账行由 handle 在首用（首次 admit / 首次投影）时惰性建出。
        session_limits = _session_limits(
            max_agent_turns_total=session_max_agent_turns_total,
            max_model_requests=session_max_model_requests,
            max_total_tokens=session_max_total_tokens,
            max_cost_usd=session_max_cost_usd,
            deadline_at=session_deadline_at,
            tool_call_limits=session_tool_call_limits,
            max_delegations=session_max_delegations,
        )
        # 校验顺序即契约（PRD §4.1）：先"二选一"（两个都给了就没有优先级问题可言），
        # 再各走各的形态校验。"非空"按 strip 后的内容判；只给了一个但内容空白（如
        # `cwd=""`）**不**当作缺省——显式传的字段必须给出明确的形态错误，静默忽略是
        # 最坏的一种"宽容"（`_resolve_cwd` / `_validate_workspace_name` 各自报出）。
        has_cwd = cwd is not None and bool(cwd.strip())
        has_workspace = workspace_name is not None and bool(workspace_name.strip())
        if has_cwd and has_workspace:
            raise WorkspacePathInvalid("workspace 与 cwd 只能二选一")
        workspace_name = self._validate_workspace_name(workspace_name)

        if session_id is None:
            session_id = str(uuid4())
        else:
            self._validate_session_id(session_id)
            if await self.has_session(session_id):
                raise ValueError("session_id is already in use")
        if cwd is not None:
            workspace = self._resolve_cwd(cwd)
        else:
            workspace = self._workspaces_root / (workspace_name or session_id)

        # 模型 catalog 校验（在落盘前，避免孤儿）；合法则记为会话初始模型，
        # 使后续 run 不传 amend 也能从事件流派生出「当前模型」（T7 #137）。
        # 统一解析点 resolve_selection（catalog + 自定义供应商 fallback）：
        # /api/models 广告的自定义条目必须在这里也能解析，否则 UI 能选、一提交
        # 就 422（feature promise 断裂）。
        initial_model_data: dict[str, Any] = {}
        if amend is not None and (
            amend.model is not None or amend.reasoning_effort is not None
        ):
            from agent_harness.model.provider_store import ProviderStore

            try:
                if amend.model is not None:
                    store = ProviderStore.for_settings(self._settings)
                    initial_model = ModelConfig.resolve_selection(
                        self._settings, amend.model, store,
                    )
                else:
                    initial_model = ModelConfig.from_settings(self._settings)
            except ConfigError as error:
                raise InvalidDecision(str(error)) from error
            if amend.reasoning_effort is not None:
                initial_model.validate_reasoning_effort(amend.reasoning_effort)
            # 默认条目名 = 「清除会话级覆盖」的同义表达（#1016）：与
            # resolve_model_target / resolve_selection 共用同一判据，不把它落成
            # 一个"等于默认模型名"的假覆盖（那会让会话事件里出现一个既非 catalog
            # 条目、又是默认链的 model_id）。
            if amend.model is not None and not ModelConfig.is_default_entry(
                self._settings, amend.model
            ):
                initial_model_data = {
                    "provider": initial_model.provider,
                    "model_id": amend.model,
                }

        if cwd is None:
            workspace.mkdir(parents=True, exist_ok=True)

        # F15 #234：会话级**权限决策**（档位 + 是否自动批准）也是会话的属性，必须随
        # session/started 落进事件流。续聊路径（resume_and_launch）读不到创建请求，
        # 只能从这里派生——不落盘就等于用户在创建时做的选择从第二轮起静默失效。
        # 不显式声明 → 不写键 → 与历史会话逐字不可区分（与模型初始值同一条规矩：
        # 有才写）。auto_approve=false 且未选档位时是审批路由（#423 弹审批卡）的
        # 唯一决策依据，但同样必须落盘，否则那条承诺在续聊时消失。
        session_start_data: dict[str, Any] = dict(initial_model_data)
        if permission_mode_explicit:
            session_start_data[SESSION_PERMISSION_MODE_KEY] = permission_mode.value
        if auto_approve_explicit:
            session_start_data[SESSION_AUTO_APPROVE_KEY] = auto_approve
        # #358 / W-14：默认权限矩阵版本**恒写**（新会话一律 v2）——续聊据此区分
        # "创建于收紧之前"的旧会话，决定沿用旧默认还是一起收紧。档位 / auto_approve
        # 的 keys 仍只在显式时写（不动，避免扰动 effective_* 语义）。
        session_start_data[PERMISSION_DEFAULTS_VERSION_KEY] = PERMISSION_DEFAULTS_VERSION

        _, wiring = await self._get_wiring()
        await self._ensure_stores()

        # 审批路由（三种，保留向后兼容）。#423：显式声明 auto_approve=false（未选
        # 档位）也走 interactive——用户承诺的是"每一步问我"，deny（全部拒绝）不兑现
        # 承诺；danger 档仍是"无需审批"，优先于 auto_approve。
        # #358 / W-14（D2 新默认）：两字段**都未声明** → interactive（workspace-write +
        # ask，读免问、写/Bash 逐次问）。这是产品级默认矩阵收紧的落点：旧默认（全自动
        # 批准）只在显式 auto_approve=true 或缺档位声明缺失时保留。
        interactive = (
            (
                permission_mode_explicit
                or (auto_approve_explicit and not auto_approve)
                or (not permission_mode_explicit and not auto_approve_explicit)
            )
            and permission_mode != PermissionPolicy.DANGER_FULL_ACCESS
        )

        approval_callback = await self._build_approval_callback(
            interactive=interactive,
            auto_approve_explicit=auto_approve_explicit,
            permission_mode_explicit=permission_mode_explicit,
            auto_approve=auto_approve,
            session_id=session_id,
        )

        launch_budget = LaunchRunBudget(limits=run_limits)
        # `#318`：根会话的 SessionBudget 端口。账键 = 自身 session_id（根）；声明 =
        # 本次请求（行由 handle 在首用时惰性建出——创建路径行必不存在）。**恒接线**，
        # 与是否配了 ceiling 无关：账（含 delegations，域默认 8）从第一个 run 起就有
        # 持久读数；没配 ceiling 的行永不触发暂停，只是记账。
        session_budget = SessionBudgetHandle(
            self._stores.delegation_tree_ledger,
            budget_key=session_id,
            root_session_id=session_id,
            limits=session_limits,
            on_tool_call_record_failure=(
                lambda: self._budget_recovery_failed_sessions.add(session_id)
            ),
        )
        runtime = await build_runtime(
            settings=self._settings,
            wiring=wiring,
            stores=self._stores,
            workspace_registry=self._workspace_registry,
            session_id=session_id,
            workspace=workspace,
            max_agent_turns=fuse.max_agent_turns,
            include_constraint_tools=True,
            permission_mode=permission_mode,
            approval_callback=approval_callback,
            session_store=self._store,
            steer_source=self._message_queues,
            # `#312`：新会话的第一个逻辑 run 也吃 run 作用域 ceiling（低预算触发
            # `run/paused` 的入口之一）。
            run_budget=launch_budget,
            # `#318`：session 作用域账（跨 run 持久；子会话经 multiagent/provider 的
            # `session_budget_port` 接到同一行）。
            session_budget=session_budget,
            # `#564`：本次请求点名的声明（create 通道 = 请求声明本身；注册名 422
            # 的无副作用拒绝点在 build_runtime，账行由 handle 惰性建出、零行写入）。
            session_declared_limits=session_limits,
            local_fuse_source=fuse.source,
            **amend_kwargs(amend),
            # `#317`：stuck 暂停要在 `run/paused` 里记下**停下那一刻**的环境 revision
            # 与策略版本（ADR-0048 D7/D8）——创建路径也没有例外：新建会话第一次开跑
            # 就可能卡循环（这是最常见的形状）。
            stuck_evidence=self._stuck_evidence_port(
                workspace=workspace, permission_mode=permission_mode,
                amend=amend,
            ),
            # #363 / W-19：显式 sandbox 后端选择（None ⇒ 部署默认）。
            sandbox_backend=sandbox_backend,
        )
        session = Session.start(
            self._store, session_id=session_id,
            started_data=session_start_data or None,
            # WS-1 #151：会话侧 cwd 锚由**创建者**赋予（这里），与 build_runtime
            # 写进映射表的 workspace_root 是同一路径、同一套规范化（AC5）。
            #
            # AC6「会话先落盘、之后才 attach 到项目」的两半：① cwd 与会话同在第一
            # 条事件里，所以"存在但没有 cwd 的会话"结构上不可能（这一半已成立）；
            # ② attach 本身是 WS-2 的 attachSession，尚不存在。上面的 build_runtime
            # 先写了 sandbox 映射表，但那张表不是 attach（它是 sandbox 生命周期
            # 记录，R6-6 刻意让它先于会话落盘，避免组装失败留下孤儿 session）——
            # WS-2 的 attachSession 必须自己按会话 header 的规范 cwd 校验，不得
            # 反过来信任映射表。
            cwd=workspace,
            # #363 / W-19：sandbox 后端选择记进 session/started（审计事实）。
            sandbox_backend=sandbox_backend,
        )

        return await self._finish_initial_creation(
            session=session,
            runtime=runtime,
            task=task,
            criteria=criteria,
            workspace=workspace,
            workspace_name=workspace_name,
            cwd=cwd,
            session_limits=session_limits,
            interactive=interactive,
            approval_callback=approval_callback,
            launch=launch,
            workflow_mode=workflow_mode,
            fuse=fuse,
            launch_budget=launch_budget,
            remember_as_procedural_rule=remember_as_procedural_rule,
            client_request_id=client_request_id,
        )

    async def _finish_initial_creation(
        self,
        *,
        session: Session,
        runtime: Any,
        task: str,
        criteria: object = None,
        workspace: Path,
        workspace_name: str | None,
        cwd: str | None,
        session_limits: SessionLimits,
        interactive: bool,
        approval_callback: ApprovalCallback | None | _InteractiveCallbackHolder,
        launch: bool,
        workflow_mode: WorkflowMode | None,
        fuse: LocalFuse,
        launch_budget: LaunchRunBudget,
        remember_as_procedural_rule: bool,
        client_request_id: str | None = None,
    ) -> LaunchResult:
        """Finish persisted creation under the same lock used by hard-delete."""
        session_id = session.session_id
        async with self._run_manager.session_lock(session_id):
            locked_events = await anyio.to_thread.run_sync(
                self._store.read_events, session_id,
            )
            if not locked_events:
                raise SessionNotFound(f"session '{session_id}' not found")
            if self._run_manager.get_active(session_id) is not None:
                raise ActiveRunConflict("session has an active run")

            # #1333：关联值随创建**主动**落 SessionMeta 索引行。落点在锁内、
            # Session.start 之后（JSONL 已有 ⇒ 关联查询与普通列表的可见性
            # 同时成立）、任何 launch 之前（run 的首次 checkpoint 走
            # update_last_checkpoint_seq，行已存在，不会再触发惰性补建）。
            # launch=False 的只建会话同样落——关联值属于创建请求，不属于 run。
            if client_request_id is not None:
                await self._session_meta_store.upsert(
                    SessionMeta(
                        session_id=session_id,
                        created_at=_utc_now_iso(),
                        client_request_id=client_request_id,
                    )
                )

            # #1193：初始工作流档在**任何 launch 之前**落盘——plan 档是 run
            # 的初始条件（工具门禁每次调用现派生 effective_workflow_mode）。
            # 此前该写入由调用方在 create_and_launch 返回后补做，run task 可
            # 先于它到达工具执行点（先 launch 后切 mode 的竞态）。launch=False
            # 的只建会话路径同样落盘（调用方声明了初始档就必须是事实）。
            if workflow_mode is not None:
                append_workflow_mode_change(session, workflow_mode)

            # W-07（#351）：Task 身份 = Session ID——创建即定义（票面 AC「真实现有
            # run 接入」）。原始目标 = 本次请求的 task 文本；cwd 不复制第二份
            # （session/started 已有单源锚）；验收清单缺省为空，Agent 稍后经
            # task/acceptance-revised 提出。空白任务维持既有行为照常起跑，只是没有
            # 可定义的任务——定义缺失由投影如实可见（GET /task → 404）。
            task_outcome = apply_task_definition(
                session, task_text=task, criteria=criteria,
            )
            if not task_outcome.ok:
                logger.warning(
                    "create_and_launch：task 文本未通过 task/defined 形状校验（%s），"
                    "跳过任务定义，会话照常启动",
                    task_outcome.reason,
                )
            else:
                # W-05（#349）：目标/约束确认后首次创建进度文件（工作指令 1）。
                # 不预判 cwd 形态：refresh 内部按 session_cwd 单源锚解析，无锚静默
                # 跳过——workspace_name 会话与显式 cwd 会话同口径收敛（审查 P3-3）。
                await self.refresh_progress_file(session_id)
            # WS-2 / #152 AC5/AC6/AC16：会话落盘之后才 attach 到项目；只对显式
            # 选定的目录做，未命名会话不因此凭空注册成项目。
            explicit_dir = workspace_name is not None or cwd is not None
            if explicit_dir and self._workspace_index is not None:
                await self._workspace_index.create(workspace, title=workspace_name)
                await self._workspace_index.attach_session(session_id)

            if interactive and isinstance(
                approval_callback, _InteractiveCallbackHolder
            ):
                approval_callback.bind_session(session)

            if not launch:
                # #204：只建会话，不调 RunManager.launch，也不创建订阅者。
                # 显式 session ceiling 在这里钉入账本；未声明时保持惰性建账。
                if session_limits.configured:
                    await self._stores.delegation_tree_ledger.ensure_session_budget(
                        session_id, root_session_id=session_id, limits=session_limits,
                    )
                # 没有 run 的路径没有终结回调，立即回收交互审批队列。
                if interactive:
                    self._approval_queues.pop(session_id, None)
                return LaunchResult(
                    session=session, run=None, subscriber=None, local_fuse=fuse,
                )

            with self._workspace_launch_guard(session_id):
                run, subscriber = self._run_manager.launch(
                    session, runtime, task,
                    user_input_metadata=(
                        {"remember_as_procedural_rule": True}
                        if remember_as_procedural_rule else None
                    ),
                )

            # run 终结时 GC approval_queue（防泄漏）
            if interactive:
                self._attach_approval_queue_gc(run, session_id)

            return LaunchResult(
                session=session, run=run, subscriber=subscriber, local_fuse=fuse,
                run_budget=launch_budget,
            )

    async def resume_and_launch(
        self,
        *,
        session_id: str,
        task: str | None = None,
        user_input_metadata: dict[str, Any] | None = None,
        local_max_agent_turns: int | None = None,
        amend: AmendOptions | None = None,
        resume_run_id: str | None = None,
        resume_basis: str | None = None,
        input_request: Mapping[str, Any] | None = None,
        include_constraint_resolution_tool: bool = True,
        run_max_agent_turns_total: int | None = None,
        run_max_model_requests: int | None = None,
        run_max_total_tokens: int | None = None,
        run_max_cost_usd: Decimal | str | float | None = None,
        run_deadline_at: Any = None,
        run_tool_call_limits: Mapping[str, Any] | None = None,
        expected_version: int | None = None,
        session_max_agent_turns_total: int | None = None,
        session_max_model_requests: int | None = None,
        session_max_total_tokens: int | None = None,
        session_max_cost_usd: Decimal | str | float | None = None,
        session_deadline_at: Any = None,
        session_tool_call_limits: Mapping[str, Any] | None = None,
        session_max_delegations: int | None = None,
        session_expected_version: int | None = None,
    ) -> LaunchResult:
        """恢复已有 Session 并追加一轮新 user input（原 POST /resume）。

        这是「续跑」而非精确恢复中断 run：新任务路径由 Session.resume 重建
        append-only 历史与 dangling 修复；同 run 路径在会话锁内重验 CAS、按需 Recovery、
        运行时装配并提交恢复事件，最后由 RunManager.launch 驱动新一轮。在途 session 拒绝。

        staged amend 字段（amend）透传给 build_runtime，与
        create_and_launch 对齐。默认 None = 当前行为不变。

        **两种恢复形态（`#312`，按 `task` 是否存在区分）**：

        - ``task`` 非空（既有语义，逐字不变）：把这段文本当作**新任务**续聊——
          新 user/message + 新 run_id。此时带同 run 恢复声明
          （``resume_run_id`` / ``expected_version`` / ``resume_basis``）是**矛盾
          组合**（又说"新任务"又说"接着那个暂停的 run"）⇒ 422，不静默选一边。
        - ``task=None``：**同 run 续跑**（票面「Ordinary budget resume needs no
          new task text」）——不落 user/message，接上被暂停的那个逻辑 run：锁内
          CAS 校验（run_id + expected_version + resume_basis + 绝对 ceiling）通过后
          落 `session/resumed` 与 `run/resumed`，再以同一 run_id 启动一次新执行。缺声明 ⇒ 422；
          状态对不上（版本过期 / run_id 不是暂停的那个 / 没有暂停 run / 在途冲突 /
          ceiling 没真提高）⇒ 409，且**零副作用**。

        ``run_max_*`` / ``run_deadline_at``（`#313` 起四维齐备，`#315` 加 deadline；
        `budget.run.*`）在两种形态下都合法：新任务 ⇒ 新 run 的初始绝对 ceiling；同 run
        续跑 ⇒ 抬高后的绝对 ceiling（**不是**增量）。各维分别判定
        （`resume_headroom_ok`）：任一维"放不下一次新准入"就整个请求 409——接受它等于让
        客户端拿到"恢复成功但立刻再次暂停"的假象。deadline 维度的判据是**严格在未来**：
        沿用一个已过去的时刻（含"没点名、沿用暂停快照里那个已过时刻"）同样在这里被拒。

        ``session_max_*`` / ``session_deadline_at`` / ``session_tool_call_limits`` /
        ``session_max_delegations``（`#318`，`budget.session.*`）在两种形态下同样合法：
        它们作用于**跨 run 持久**的 session 账行（durable 真源在 `session_budgets`），
        点名 = **CAS 更新**（`03 §3.4`：绝对 ceiling + 版本化乐观锁）——必须同时带
        ``session_expected_version``（账行当前 version；缺失 ⇒ 422，不是猜 1），
        版本不符 / 任一生效 ceiling 低于已消耗 / 生效 ceiling 放不下一次新准入
        （headroom）⇒ 409 且账行零改动（判据全部在账本 `update_session_limits` 的
        单个事务里）。行尚不存在时点名 = 首次钉死（建行，无需 CAS——没有可竞争的
        版本）。未点名 ⇒ 账行原样沿用：handle 的声明取**账行现值**，绝不拿本次请求的
        （可能为 None 的）声明重新 ensure——那会在重启/续聊时把抬过高的 ceiling
        静默收紧回去。CAS 更新先于 workspace / 恢复等后续步骤：409 的拒绝点尽量靠前；
        代价是 CAS 成功后若后续步骤失败，ceiling 抬升已生效（绝对 ceiling 只放宽不
        收紧，且带审计事件——比"先落 session/resumed 再 409"诚实）。

        对账闸门（`#315`）：账本上还有未结清的副作用（`RUNNING` / `UNKNOWN` /
        `NEED_RECONCILE`，或带"未证"标记的行）时，本入口先走 `recover()`——对账优先于
        恢复（`03 §5`）。没有 ReconcileCallback 时那条路径**安全拒绝**（409「存在未
        reconcile 的副作用」），不伪造结果、不盲目重跑（不变量 #13/#14）。
        """
        if (
            user_input_metadata
            and user_input_metadata.get("remember_as_procedural_rule") is True
            and (task is None or not task.strip() or resume_run_id is not None)
        ):
            raise ValueError(
                "remember_as_procedural_rule requires a non-blank new user task"
            )
        self._validate_session_id(session_id)
        existing = await anyio.to_thread.run_sync(
            self._store.read_events, session_id
        )
        if not existing:
            raise SessionNotFound(f"session '{session_id}' not found")
        # #1359 AC10：resume 后自动续跑必须**重新授权**（抄 dsh：resume 是新进程
        # 上下文，旧进程的 armed 不继承）。放在这里 = 任何 resume 失败路径都不会
        # 留下 armed（失败不改任何状态，成功也必须先 disarm 再由 `/goal resume` 武装）。
        # 判据是**入口形态**而不是"谁调用"：只有真正的 resume / replay —— 同 run
        # 续跑（``task=None``）或显式带 ``resume_run_id`` / ``resume_basis`` —— 才
        # disarm。普通新任务消息（``send_message`` / POST /resume 带 task / 内部 goal
        # 轮次投递，三者都把正文当新任务）不是 resume：在这里 disarm 会让
        # `/goal create` 之后的**第一条用户消息**把授权扔掉，目标从此不再自动续跑。
        if task is None or resume_run_id is not None or resume_basis is not None:
            self._goal_armed.discard(session_id)
            # 决策 b 的一轮额度同寿命：授权被撤销时额度也不该留着（否则之后
            # 某条重新武装的路径会凭空多跑一轮）。
            self._goal_resume_round_allowance.discard(session_id)
        if session_id in self._budget_recovery_failed_sessions:
            from agent_harness.recovery.scan import record_constraint_tool_results

            await self._ensure_stores()
            budget_key = session_budget_key(existing, session_id=session_id)
            try:
                replayed = await record_constraint_tool_results(
                    existing,
                    budget_key=budget_key,
                    recorder=self._stores.delegation_tree_ledger.record_session_tool_call,
                )
            except Exception as error:
                raise BudgetConflict(
                    "约束澄清工具的 session 预算账未能恢复，拒绝启动该会话的新 run。"
                ) from error
            if replayed == 0:
                raise BudgetConflict(
                    "约束澄清工具的持久结果缺失，拒绝启动该会话的新 run。"
                )
            self._budget_recovery_failed_sessions.discard(session_id)
        if task is not None:
            _raise_if_pending_user_input(existing, resume_action=_RESUME_NEW_TASK_ACTION)
        # 同 run 恢复先把暂停快照里的逐维策略面还原回本次 amend（ADR-0048 D6/D8）。位置在
        # fuse **之前**：档位同时是 ceiling 的输入（`_profile_turn_ceiling`），两处必须同一个
        # 值；也在 `_amend_with_session_model` 之前——那一跳若发生在暂停之后，是用户真实的
        # 策略变更，优先级高于快照（还原函数内部为此让开了模型这一维）。
        if task is None and resume_run_id is not None:
            amend = _restore_policy_inputs(
                amend,
                paused_policy_inputs(existing, run_id=resume_run_id),
                existing,
            )
        # #372（ADR-0048 残余 16）：委派子会话的档位由它自己的 AgentSpec 决定，
        # 恢复入口按 session/started 的 agent_id 重建收窄工具面（build_runtime 的
        # profile 过滤）。子会话的授权不可经恢复请求改写：请求点名别的档位不生效
        # （warn + 子会话 spec 胜），省略也不回落到全集。位置在 fuse 解析之前——
        # `_profile_turn_ceiling` 取的必须与真正生效的同一个档位（ADR-0044 D1）。
        child_profile = _delegated_child_agent_profile(existing)
        if child_profile is not None:
            if amend is not None and amend.agent_profile not in (None, child_profile):
                logger.warning(
                    "委派子会话 %s 的档位由其 AgentSpec（%s）决定，恢复请求的"
                    " agent_profile=%r 不生效",
                    session_id, child_profile, amend.agent_profile,
                )
            amend = replace(amend or AmendOptions(), agent_profile=child_profile)
        # #1085 修回（P4-2）：具名布尔——`child_profile` 非空即委派子会话。
        is_delegated_child = child_profile is not None
        # local fuse（#308）：位置在只读前置检查之后、`Session.resume` 追加事件之前——
        # 被拒请求不写 session/resumed、不建目录。
        fuse = resolve_local_fuse(
            deployment=self._settings.local_max_agent_turns,
            profile=_profile_turn_ceiling(amend),
            request=local_max_agent_turns,
        )
        # run 作用域 ceiling（`#313`）：与创建路径同一个装配点、同一条"先校验后副作用"
        # 纪律；形态非法 / 不可强制的维度在这里 422（不写 session/resumed、不建目录）。
        run_limits = _run_limits(
            max_agent_turns_total=run_max_agent_turns_total,
            max_model_requests=run_max_model_requests,
            max_total_tokens=run_max_total_tokens,
            max_cost_usd=run_max_cost_usd,
            deadline_at=run_deadline_at,
            tool_call_limits=run_tool_call_limits,
        )
        # session 作用域（`#318`）：账键 = 树根（子会话续聊也落同一行）；现状行先读
        # （只读）——它决定 CAS 判定与 handle 的建行声明。表先于读（`_ensure_stores`
        # 幂等，与 `_unreconciled_tool_calls` 同一条纪律）。
        await self._ensure_stores()
        budget_key = session_budget_key(existing, session_id=session_id)
        session_row = await self._stores.delegation_tree_ledger.get_session_budget(
            budget_key
        )
        # 工作目录路径（**只读**：`session_cwd` 是纯事件读，不建目录、不写映射表）——
        # `#317` 的 stuck 证据与 `#564` 的 pre-CAS 校验都要用它，所以提到 session 账
        # 处理之前；真正的归属对账 / mkdir / is_dir 仍在下面（那里的顺序契约不变）。
        persisted_cwd = session_cwd(existing)
        evidence_workspace = (
            Path(persisted_cwd) if persisted_cwd is not None
            else self._workspaces_root / session_id
        )
        # 点名任一 session 维 ⇒ 账行 CAS 更新（绝对 ceiling + 乐观锁 + headroom，
        # 判定全在账本单事务里 ⇒ 409 零改动）。行不存在 = 首次钉死，无版本可竞争。
        session_limits = _session_limits(
            max_agent_turns_total=session_max_agent_turns_total,
            max_model_requests=session_max_model_requests,
            max_total_tokens=session_max_total_tokens,
            max_cost_usd=session_max_cost_usd,
            deadline_at=session_deadline_at,
            tool_call_limits=session_tool_call_limits,
            max_delegations=session_max_delegations,
        )
        # `#564` 裁决 (a)：**校验前置**——session 请求声明的注册名校验提到 eager
        # CAS **之前**（`_ensure_stores` 的幂等建表在其前执行，但那不是会话工作）。
        # 修复前 merge-only 的 CAS 先把坏名并入账行再 422，一次打错的请求就把
        # 会话毒成不可恢复态（普通 resume 恒 422）。判据需要根 registry（树级
        # 语义，裁决 (b) 口径），构造归组合层 ⇒ 走注入端口
        # （`SessionDeclarationValidator`，见其 docstring）。
        if (
            session_limits.tool_call_limits
            and self._validate_session_declaration is not None
        ):
            await self._validate_session_declaration(
                session_limits,
                session_id=session_id,
                workspace=evidence_workspace,
                agent_profile=(amend.agent_profile if amend is not None else None),
                include_constraint_resolution_tool=include_constraint_resolution_tool,
            )
        if session_limits.configured:
            if session_row is not None:
                if session_expected_version is None:
                    raise BudgetRejection(
                        "点名了 budget.session.* 的恢复必须带 session_expected_version"
                        "（账行的 CAS 乐观锁；`03 §3.4`）"
                    )
                await self._stores.delegation_tree_ledger.update_session_limits(
                    budget_key,
                    expected_version=session_expected_version,
                    limits=session_limits,
                )
                session_row = await self._stores.delegation_tree_ledger.get_session_budget(
                    budget_key
                )
            else:
                # 行不存在 = 首次钉死（上面的 docstring），没有可竞争的版本——
                # 此时带不带 expected_version 都走建行（带了也忽略：客户端不可能
                # 在"行不存在"的投影上拿到过版本，带版本只是过期认知，不是竞争）。
                await self._stores.delegation_tree_ledger.ensure_session_budget(
                    budget_key, root_session_id=budget_key,
                    limits=session_limits,
                )
        # handle 的声明 = **账行现值**（点名后即更新后的行）；行不存在才是请求声明。
        # 拿请求声明当 ensure 声明会把抬过的 ceiling 收紧回去（重启收紧回退 bug）。
        session_budget = SessionBudgetHandle(
            self._stores.delegation_tree_ledger,
            budget_key=budget_key,
            root_session_id=budget_key,
            limits=(
                session_row.limits if session_row is not None else session_limits
            ),
            on_tool_call_record_failure=(
                lambda: self._budget_recovery_failed_sessions.add(session_id)
            ),
        )
        # T7 #137：未显式指定 model 时用会话派生的当前模型（切换后下一轮生效）。
        amend = _amend_with_session_model(amend, existing, self._settings)
        if self._run_manager.get_active(session_id) is not None:
            raise ActiveRunConflict("session has an active run")
        # （persisted_cwd / evidence_workspace 已在 session 账处理前算好——`#564`
        # 的 pre-CAS 校验与这里的 stuck 证据用同一份派生，不重复读事件。）
        # 会话级权限档（事件派生；未声明 = 默认档）——同样提前：它既是下面装配点的
        # 入参，也是 stuck 证据端口里"策略版本"的一维（两处必须同一个值）。
        effective_mode = _effective_permission_mode(existing)
        # `#317`：stuck 暂停的证据端口（环境 revision + 策略版本）。**唯一**构造点，
        # 三处消费（阶段一 / 阶段二的恢复依据现算，以及下面 build_runtime 的暂停快照）
        # ——同一份输入 ⇒ 暂停侧与恢复侧必然算同一个值（ADR-0048 D7/D8）。
        stuck_evidence = self._stuck_evidence_port(
            workspace=evidence_workspace,
            permission_mode=(
                effective_mode if effective_mode is not None
                else PermissionPolicy.WORKSPACE_WRITE
            ),
            amend=amend,
        )
        # `#312`：同 run 续跑 vs 新任务续聊二选一（判定见方法 docstring）。全部
        # 只读——放在 workspace 对账/mkdir 之前，被拒请求既不建目录也不落任何事件。
        same_run_resume = task is None
        #: 同 run 续跑的三个声明（None 检查后收窄为必填；两阶段都要用同一份值）。
        claim_run_id: str = ""
        claim_version: int = 0
        claim_basis: str = ""
        if same_run_resume:
            if resume_run_id is None or expected_version is None or resume_basis is None:
                raise BudgetRejection(
                    "同 run 续跑必须带 run_id + expected_version + resume_basis"
                    "（03 §5：请求 MUST 标识被暂停的 run_id、带 expected_version 与 "
                    "resume_basis，并给出绝对 ceiling）"
                )
            claim_run_id, claim_version, claim_basis = (
                resume_run_id, expected_version, resume_basis,
            )
            if claim_basis == RESUME_BASIS_USER_INPUT and input_request is None:
                raise BudgetRejection(
                    "user_input 恢复必须提交 input_request 回答"
                )
            if claim_basis != RESUME_BASIS_USER_INPUT and input_request is not None:
                raise BudgetRejection(
                    "input_request 只适用于 resume_basis=user_input"
                )
            # 阶段一（锁内只读）：CAS 读侧。**先**在这里失败，才不会出现"先建目录/
            # 先 append 再拒绝"；真正的提交在阶段二（`_commit_paused_resume`），
            # 两次校验共用 `_paused_resume_state`——规则只有一份。
            launch_budget = await self._plan_paused_resume(
                session_id=session_id, run_id=claim_run_id,
                expected_version=claim_version, limits=run_limits,
                resume_basis=claim_basis,
                input_request=input_request,
                # `#318`：session 维触发的暂停，session CAS 已在上方完成 ⇒ 豁免
                # "必须点名 run 维 ceiling"（run headroom 仍照判）。
                session_ceiling_raised=session_limits.configured,
                # `#317`：stuck 暂停的"环境变了没有"要现算——阶段一就该挡住无依据的
                # 恢复（阶段二再算一次是同一条规则、同一份输入；见 ADR-0048 D7）。
                port=stuck_evidence,
            )
        else:
            if (
                resume_run_id is not None or expected_version is not None
                or resume_basis is not None or input_request is not None
            ):
                raise BudgetRejection(
                    "请求同时带了新任务文本与同 run 恢复声明（run_id / "
                    "expected_version / resume_basis）：两者是不同动作，请二选一"
                    "（同 run 续跑不传 task）"
                )
            launch_budget = LaunchRunBudget(limits=run_limits)

        # 工作目录归属对账（#266）：必须在 `Session.resume/load` **之前**——那两处会
        # `registry.get()`，而实例化 Sandbox 时会 mkdir 工作目录：外部 cwd 被用户删掉
        # 之后会被凭空建回来，"目录没了"从此看不见（旧用例用 MagicMock registry，
        # 正好绕开了这个 mkdir）。对账只读注册表的登记事实，不实例化任何 Sandbox。
        # （persisted_cwd 上面已读，沿用同一份。）
        if persisted_cwd is None:
            # 历史遗留（无 cwd 锚）：兼容语义逐字不变——默认目录 + 确保它存在。
            workspace = self._workspaces_root / session_id
            workspace.mkdir(parents=True, exist_ok=True)
        else:
            workspace = Path(persisted_cwd)
            self._reconcile_workspace_binding(session_id, persisted_cwd, existing)
            if not workspace.is_dir():
                raise SessionCwdUnavailable(
                    f"session '{session_id}' 的 cwd 不存在或不是目录: {workspace}"
                )

        # T8 #138：崩溃遗留（悬空 tool_call / 无终态 run）必须走 Ledger
        # reconcile——Session.resume 的 dangling 兜底对 RUNNING/UNKNOWN 的
        # tool_call 一律伪造「结果未知」，等于替高风险副作用猜结论
        # （不变量 #13/#14）。recover() 是唯一恢复入口：UNKNOWN 无 callback
        # 时安全拒绝（→ 409），确定性项精确回填后再 load 继续跑。
        #
        # `#315`：触发条件加了第三类——**非悬空**但账本上未结清的行。deadline 到点时
        # 在途的 MUTATING 调用会以 `UNKNOWN` 落账（不是悬空：它的 tool/result 事件
        # 已经写了，缺的是"副作用到底发生了没有"），旧判据（只看事件）放行它，于是
        # "对账优先于恢复"（`03 §5`）在这条路径上无从成立。判据从事件扩到账本：
        # 任一操作仍在 RUNNING / UNKNOWN / NEED_RECONCILE（或带"未证"标记）⇒ 先
        # reconcile。没有 ReconcileCallback 时 recover() 安全拒绝（→ 409），
        # 这正是"不盲目重跑高风险副作用"（不变量 #14）要的结果。
        #
        # 不在这里 catch ValueError → SessionNotFound（BUG-011 移除）：会话存在性
        # 已在上方 `if not existing` 判定过，此后的异常都不是「不存在」。旧映射把
        # `Session.load` 的 seq 冲突（数据完整性）一律谎报成 404，客户端只能显示
        # `Send failed: 404`。现在 load/resume 抛类型化领域异常（SeqConflict /
        # SessionNotFound），由端点各自的 except 元组精确翻译。
        # #372 AC4：新任务恢复是否需要"装配成功后补落恢复标记"——三条腿里只有
        # 无 recovery 的分支为 True（见下）；同 run 腿在 `_commit_paused_resume`
        # 锁内先装配后落标记（无孤儿形态），recovery 腿的标记由 recover() 自己落。
        deferred_session_resume = False
        if same_run_resume:
            # 同 run 的 Recovery 判定与写入都延迟到锁内 CAS 胜者路径；recover()
            # 会追加 session/resumed，输家不能在锁外执行它。
            session = Session.load(
                self._store,
                session_id,
                workspace_registry=self._workspace_registry,
            )
        else:
            needs_recovery = (
                detect_dangling(existing)
                or detect_unterminated_runs(existing)
                or await self._has_unreconciled_operations(session_id)
            )
            if needs_recovery:
                await self.recover(session_id)
                session = Session.load(
                    self._store,
                    session_id,
                    workspace_registry=self._workspace_registry,
                )
            else:
                # #372 AC4（ADR-0048 残余 13/16 同族）：恢复标记**延迟到装配成功
                # 之后**再落（下方 build_resume_runtime 之后）——旧顺序是先
                # Session.resume（落 session/resumed）再装配，装配期失败（模型
                # 解析 / workspace / 档位解析）就把标记留成孤儿。此分支无
                # dangling（detect_dangling 已为 False）、无 recovery 事件，聚合
                # 在 launch 前才需要。
                session = None
                deferred_session_resume = True

        # F15 #234 + F18-A #282：权限决策（档位 + 是否自动批准）从事件流派生——创建时
        # 显式声明**或**会话内改过档（permission/changed，最后一次胜）都作数。续聊路径
        # 没有创建请求可读，硬编码默认值就等于"用户的选择只管第一条消息"——所以在续聊
        # 入口把会话级决策与审批回调一起重建，和 create_and_launch 同一套装配。
        #
        # 未声明（历史会话 / 用户没选）→ 行为逐字不变：workspace-write + None
        # （build_runtime 对 None 的语义 = 安全默认 auto-approve）。
        effective_mode = _effective_permission_mode(existing)
        effective_auto = _effective_auto_approve(existing)

        # #358 / W-14：默认权限矩阵版本 + 旧 Session 迁移判定（§3.5 / §3.6）。
        # v2 标记（`session/started.permission_defaults_version == 2`）⇒ 新默认会话；
        # 无标记、无 permission/changed、且未显式声明档位/auto_approve ⇒ "创建于收紧
        # 之前"的旧会话：沿用旧默认 + 一次性提示 + 落迁移事件。
        started_data = next(
            (event.data for event in existing if event.type == SESSION_STARTED), None
        )
        defaults_v2 = (
            started_data is not None
            and started_data.get(PERMISSION_DEFAULTS_VERSION_KEY)
            == PERMISSION_DEFAULTS_VERSION
        )
        changed_events = [
            event for event in existing if event.type == PERMISSION_CHANGED
        ]
        # 迁移标记只认"当前生效的那条" permission/changed（最后一条）——迁移之后若
        # 用户又显式改过档（ADR-0041），后写的 permission/changed 胜出，不能再用旧默认
        # 覆盖用户的显式改动。
        last_change = changed_events[-1] if changed_events else None
        migrated = (
            last_change is not None
            and last_change.data.get("permission_migration")
            == LEGACY_V1_DEFAULTS_MIGRATION
        )
        legacy_unmigrated = (
            not defaults_v2
            and not changed_events
            and effective_mode is None
            and effective_auto is None
        )
        resume_warnings: list[str] = []

        async def build_resume_runtime(
            budget: LaunchRunBudget,
        ) -> tuple[Any, bool, ApprovalCallback | None | _InteractiveCallbackHolder]:
            _, wiring = await self._get_wiring()
            await self._ensure_stores()
            interactive = False
            approval_callback: ApprovalCallback | None | _InteractiveCallbackHolder
            if migrated:
                # #358：旧 Session 已迁移过（迁移事件在位）——沿用旧默认（auto-approve
                # 回调 None），不再提示（幂等）。用户的显式历史选择原样兑现。
                permission_mode = PermissionPolicy.WORKSPACE_WRITE
                approval_callback = None
            elif legacy_unmigrated:
                # #358：迁移前创建的旧会话——沿用旧默认（不强制收紧），一次性提示
                # （log + LaunchResult.warnings + 迁移事件三面）。
                permission_mode = PermissionPolicy.WORKSPACE_WRITE
                approval_callback = None
                resume_warnings.append(LEGACY_V1_DEFAULTS_WARNING)
                logger.warning(
                    "会话 %s 创建于默认权限收紧（#358）之前，沿用旧默认 "
                    "workspace-write + auto-approve；本次已落迁移事件（仅提示一次）",
                    session_id,
                )
            elif defaults_v2 and effective_mode is None and effective_auto is None:
                # #358（D2 新默认）：v2 新会话未显式声明 → workspace-write + ask
                # （读免问、写/Bash 逐次问），与创建路径同一条 interactive 路由。
                permission_mode = PermissionPolicy.WORKSPACE_WRITE
                interactive = True
                approval_callback = await self._build_approval_callback(
                    interactive=True,
                    auto_approve_explicit=False,
                    permission_mode_explicit=False,
                    auto_approve=False,
                    session_id=session_id,
                )
            elif effective_mode is None:
                permission_mode = PermissionPolicy.WORKSPACE_WRITE
                if effective_auto is False:
                    # #423：创建时声明"不自动批准"（未选档位）→ 续聊同样弹审批卡
                    # （interactive 路由），与创建路径同判据，不在这里发明第二套判定。
                    # （#423 之前这里复原的是 deny 路由——"每一步问我"被降级成
                    # "全部拒绝"，同样不兑现承诺。）
                    # #545：这里构建了 holder 就必须同步置外层 interactive——
                    # service 尾部的 bind_session 与审批队列 GC 都只认这个标志，
                    # 漏置 ⇒ 回调 _session 恒 None，/messages 一遇审批即 RuntimeError。
                    interactive = True
                    approval_callback = await self._build_approval_callback(
                        interactive=True,
                        auto_approve_explicit=True,
                        permission_mode_explicit=False,
                        auto_approve=False,
                        session_id=session_id,
                    )
                else:
                    approval_callback = None
            else:
                permission_mode = effective_mode
                # danger-full-access 是"无需审批"档，与创建路径同判据（那边的 interactive
                # 同样排除它），不要在这里发明第二套判定。
                interactive = effective_mode is not PermissionPolicy.DANGER_FULL_ACCESS
                approval_callback = await self._build_approval_callback(
                    interactive=interactive,
                    # 续聊请求体不承载这两个创建期标志；interactive 分支在前，二者不参与
                    # 判定（非 interactive 时 permission_mode_explicit=True 会让 deny 分支
                    # 也不成立 → None，即 danger 档的正确结果）。
                    auto_approve_explicit=False,
                    permission_mode_explicit=True,
                    auto_approve=False,
                    session_id=session_id,
                )

            runtime = await build_runtime(
                settings=self._settings,
                wiring=wiring,
                stores=self._stores,
                workspace_registry=self._workspace_registry,
                session_id=session_id,
                workspace=workspace,
                max_agent_turns=fuse.max_agent_turns,
                # #1085（#663 AC01）：委派子会话恢复时不重建约束工具入口。
                # 约束工具只属于直接服务用户的根会话（上游 #372 已按子会话
                # 自己的 AgentSpec 重建收窄工具面）。
                include_constraint_tools=not is_delegated_child,
                include_constraint_resolution_tool=(
                    include_constraint_resolution_tool and not is_delegated_child
                ),
                permission_mode=permission_mode,
                approval_callback=approval_callback,
                session_store=self._store,
                steer_source=self._message_queues,
                # `#312`：run 作用域账本（新 run 的初始 ceiling / 同 run 续跑的
                # 同一 run_id + 新版本 + 已消耗快照）。装配点只消费，判定在
                # `agent/run_budget.py` 与 `_paused_resume_state`。
                run_budget=budget,
                # `#318`：session 作用域账（跨 run 持久；声明 = 账行现值，见上方装配）。
                session_budget=session_budget,
                # `#564`：本次请求点名的声明（resume 通道已在 eager CAS 前核过同一
                # 份，此处是防御性二道闸；账行现值的陈旧名在装配层降告警）。
                session_declared_limits=session_limits,
                # 生效 fuse 的**来源**也是投影事实（`11 §6.1` 的可执行性口径）：
                # 装配层不重判策略，只把它传给 run/paused 的 limits 快照。
                local_fuse_source=fuse.source,
                # `#317`：既有会话的新 run 也要在暂停时记下环境 / 策略快照——必须是**同一个**
                # `stuck_evidence` 实例（上面阶段一 / 阶段二现算恢复依据用的那个），否则
                # environment / policy 两条依据在恢复侧一律"无快照可比"（ADR-0048 D7）。
                stuck_evidence=stuck_evidence,
                **amend_kwargs(amend),
            )
            return runtime, interactive, approval_callback
        # 交互式审批：session 已存在，直接绑定（创建路径是"先 holder 后 Session.start"，
        # 这里顺序反过来，但注入点相同）。同 run 续跑会换一枚聚合（见 `_commit_paused_resume`），
        # 所以绑定必须在提交**之后**，否则绑到的是不再被驱动的那一枚。
        if same_run_resume:
            # 锁覆盖 CAS、必要 Recovery 与运行时装配；失败的恢复/装配不会留下
            # run/resumed，迟到输家也不会先写 recovery/session 事件或构造模型。
            (
                launch_budget, session, runtime,
                interactive, approval_callback,
            ) = await self._commit_paused_resume(
                session_id=session_id, run_id=claim_run_id,
                expected_version=claim_version, limits=run_limits,
                resume_basis=claim_basis, fuse=fuse,
                input_request=input_request,
                session_budget=session_budget,
                # `#318`：与阶段一同一格豁免输入（两阶段共用同一份判定）。
                session_ceiling_raised=session_limits.configured,
                # `#317`：阶段二要把依据落进 `run/resumed.resume_evidence`——**必须**
                # 带上端口（缺了它本次观测全为 None，环境 / 策略两条依据一律判"无快照
                # 可比"而来不到这里）。两阶段共用同一枚端口 ⇒ 同一份输入。
                port=stuck_evidence,
                runtime_builder=build_resume_runtime,
            )
            # 与硬删共享 session lock：commit 与 launch 之间若删除先完成，重读会
            # 发现会话已消失；删除若后到，则看到新 run 并由在途守卫拒绝。
            async with self._resume_lock(session_id):
                locked_events = await anyio.to_thread.run_sync(
                    self._store.read_events, session_id,
                )
                if not locked_events:
                    raise SessionNotFound(f"session '{session_id}' not found")
                # W-06（#350）：服务重启/同 run 恢复的重读点——从磁盘重读并对账后
                # 把文件刷成当前投影（外部编辑在场时 writer 守卫拒绝覆写，冲突经
                # progress_file_status 呈现，绝不静默覆盖用户手改）。
                await self.refresh_progress_file(session_id)
                return self._bind_and_launch(
                    session=session, runtime=runtime, task=task,
                    user_input_metadata=user_input_metadata,
                    interactive=interactive, approval_callback=approval_callback,
                    fuse=fuse, launch_budget=launch_budget,
                    warnings=resume_warnings, legacy_migration=legacy_unmigrated,
                )
        # #560-B：新任务 launch 的 CAS 临界区（锁 owner = RunManager，跨请求共存）。
        # "判 idle → 启动"必须是**一个**原子判定：上方那次 get_active 只是快速
        # 预检，锁内复查才是唯一权威 CAS 点——输家在这里拿 ActiveRunConflict
        # （send_message 的 idle 分支据此回退入队），而不是两个赢家各自 launch
        # 出两个并发驱动同一会话的 run：两个聚合从同一磁盘快照各自推算 seq，
        # begin_run 撞号被 store fail-closed 拒绝（#560-B 的"排队消息的 run
        # 必败"）。锁内重读聚合与 `_commit_paused_resume` 同一条纪律：
        # `Session.resume` 读到的那枚聚合就是交给 runtime 的一枚，seq 计数器
        # 不可能落后于任何已落盘事件。锁不跨 run 生命周期：launch 只创建 task，
        # run 本身由 _drive 独立驱动（`session_lock` 的既有边界）。
        async with self._resume_lock(session_id):
            if self._run_manager.get_active(session_id) is not None:
                raise ActiveRunConflict("session has an active run")
            locked_events = await anyio.to_thread.run_sync(
                self._store.read_events, session_id,
            )
            if not locked_events:
                raise SessionNotFound(f"session '{session_id}' not found")
            if task is not None:
                _raise_if_pending_user_input(
                    locked_events, resume_action=_RESUME_NEW_TASK_ACTION,
                )
            runtime, interactive, approval_callback = await build_resume_runtime(launch_budget)
            if deferred_session_resume:
                # #372 AC4：装配成功后才落恢复标记（dangling 修复与标记语义仍
                # 单一来源于 Session.resume；本分支无 dangling、无 recovery 事件，
                # 这里只会追加 session/resumed 本身）。
                session = Session.resume(
                    self._store,
                    session_id,
                    workspace_registry=self._workspace_registry,
                )
            # W-06（#350）：服务重启/新任务恢复的重读点（与同 run 分支同口径；
            # 外部编辑在场时 writer 守卫拒绝覆写，冲突经 progress_file_status 呈现）。
            await self.refresh_progress_file(session_id)
            return self._bind_and_launch(
                session=session, runtime=runtime, task=task,
                user_input_metadata=user_input_metadata,
                interactive=interactive, approval_callback=approval_callback,
                fuse=fuse, launch_budget=launch_budget,
                warnings=resume_warnings, legacy_migration=legacy_unmigrated,
            )

    def _bind_and_launch(
        self, *, session: Session, runtime: Any, task: str | None,
        user_input_metadata: dict[str, Any] | None,
        interactive: bool,
        approval_callback: ApprovalCallback | None | _InteractiveCallbackHolder,
        fuse: LocalFuse, launch_budget: LaunchRunBudget,
        warnings: list[str] | None = None,
        legacy_migration: bool = False,
    ) -> LaunchResult:
        """绑定审批回调 → launch → 审批队列 GC（同 run / 新任务两条路径共用）。

        launch 是"开 run"的提交点：调用方决定它落在哪个互斥域内（新任务在
        `_resume_lock` 临界区内，同 run 续跑在 `_commit_paused_resume` 返回后）。

        `legacy_migration`（#358）：旧 Session 首次续聊时，在 launch **之前**落一条
        `permission/changed` 迁移事件（复用 §3.6 的三面之一）。放在 launch 前是为了让
        本次 run 的 `effective_*` 与落盘事实一致。
        """
        with self._workspace_launch_guard(session.session_id):
            if legacy_migration:
                append_legacy_defaults_migration(session)
            if (
                interactive
                and isinstance(approval_callback, _InteractiveCallbackHolder)
            ):
                approval_callback.bind_session(session)
            run, subscriber = self._run_manager.launch(
                session, runtime, task, user_input_metadata=user_input_metadata
            )
        # run 终结时 GC approval_queue（与创建路径同一条防泄漏路径）。
        if interactive:
            self._attach_approval_queue_gc(run, session.session_id)
        return LaunchResult(
            session=session, run=run, subscriber=subscriber, local_fuse=fuse,
            run_budget=launch_budget,
            warnings=list(warnings) if warnings else [],
        )

    @contextmanager
    def _workspace_launch_guard(self, session_id: str) -> Iterator[None]:
        """Check and hold the workspace deletion fence through the launch commit."""
        registry_guard = getattr(
            type(self._workspace_registry), "workspace_restore_guard", None
        )
        if registry_guard is None:
            yield
            return

        from agent_harness.sandbox.registry import WorkspaceBindingError

        with ExitStack() as stack:
            try:
                stack.enter_context(
                    registry_guard(self._workspace_registry, session_id)
                )
            except (KeyError, WorkspaceBindingError) as error:
                raise ActiveRunConflict(
                    "session workspace is being hard-deleted; refusing to launch"
                ) from error
            yield

    # ── 暂停 run 的同 run 恢复（`#312`）──────────────────────────────

    def _resume_lock(self, session_id: str) -> asyncio.Lock:
        """同会话恢复的 CAS 临界区（进程内互斥；durable 互斥靠 `run/resumed` 自身）。

        锁**取自 `RunManager`**（它才是每会话状态的常驻 owner）：Web 传输层每个请求
        新建一个服务实例，锁挂在服务实例上等于没有互斥（两个并发 resume 会各自读到
        同一个 version 然后都开工）。见 `RunManager.session_lock` 的注释。
        """
        return self._run_manager.session_lock(session_id)

    def _stuck_evidence_port(
        self, *, workspace: Path, permission_mode: PermissionPolicy | None,
        amend: AmendOptions | None,
    ) -> StuckEvidencePort:
        """stuck 暂停的观测端口（`#317`；ADR-0048 D8）——**唯一**构造点。

        三个调用点（创建 / 续聊 / 恢复依据现算）都走它，输入取自同一组语义：交给
        `build_runtime` 的档位与生效 amend（模型 / profile / reasoning / providers）。
        若三个点各写一份摘要输入，暂停快照与恢复侧的重算就会各算一套值——那正是
        fail-open 的来源（其实没变，却被算成"变了"，于是无依据也放行）。

        **ceiling 类不入摘要**（local fuse 的值与来源）：它们不是策略面，而且恢复请求
        可以自己改——算进去就等于给了一条"抬一格 fuse 换一次放行"的侧门。算法侧的
        理由与残余见 `resume_evidence.policy_version_of`。

        `workspace` 只记路径：环境 revision 在 `current()` 那一刻现算——暂停侧要的是
        "停下的那一刻"，恢复侧要的是"请求这一刻"，两者本来就该是各自的最新事实。

        组装本身在 `resume_evidence.evidence_port`（**唯一**构造点，CLI 的创建路径也走
        它）：这里只负责把"本次生效策略"从服务层手里取出来——那是本层才有的输入。
        """
        return evidence_port(
            workspace=workspace,
            permission_mode=permission_mode,
            model=amend.model if amend is not None else None,
            agent_profile=amend.agent_profile if amend is not None else None,
            reasoning_effort=amend.reasoning_effort if amend is not None else None,
            context_providers=amend.context_providers if amend is not None else None,
        )

    def _resume_evidence(
        self, events: list, *, run_id: str | None, port: StuckEvidencePort | None,
    ) -> ResumeEvidence | None:
        """恢复请求这一刻的**现场观测**（`#317`；ADR-0048 D7）。

        只对 **stuck 暂停**算：其余暂停的恢复与这三类依据无关（预算 / deadline 的依据
        就是请求里的新绝对值），为它们跑一次工作区全树 walk 是白付代价。

        "相关 steer"只读事件流（不需要端口）；环境 / 策略两条来自端口，端口缺席 ⇒ 那两个
        值为 `None`（fail-closed：`stuck_resume_evidence` 会按"无快照可比"拒掉它们，
        而不是放行）。
        """
        paused = latest_paused_run(events)
        if paused is None or paused.run_id != run_id or paused.reason != REASON_STUCK:
            return None
        observed = port.current() if port is not None else None
        return ResumeEvidence(
            relevant_steer_seq=relevant_steer_seq(
                events, run_id=paused.run_id, pause_seq=paused.pause_seq,
            ),
            environment_revision=(observed.environment_revision if observed else None),
            policy_version=(observed.policy_version if observed else None),
        )

    def _paused_resume_state(
        self,
        events: list,
        *,
        run_id: str | None,
        expected_version: int | None,
        limits: RunLimits,
        resume_basis: str | None,
        input_request: Mapping[str, Any] | None = None,
        resume_evidence: ResumeEvidence | None = None,
        session_ceiling_raised: bool = False,
    ) -> tuple[PausedRun, RunLimits, ResumeEvidence | None]:
        """恢复声明的唯一权威判定（纯函数；锁由调用方持有）。

        没有暂停 run ⇒ 409（不是 422）：客户端拿着一个**曾经**存在的暂停版本
        来恢复，对不上的是状态而不是形状——与"版本过期"同一族（`11 §6.1`），
        且同样不启动任何 model / tool / child 工作。

        返回 `(暂停事实, 生效 ceiling 集合, 现场观测)`：第二个由 `validate_resume` 算出
        （请求点名的维度取请求值、未点名的沿用暂停时的值），**两个阶段都用它**——阶段一
        算出的 launch 上下文与阶段二落的 `run/resumed.limits` 必须是同一份集合；第三个是
        stuck 恢复的观测（非 stuck 为 `None`），阶段二拿它写 `run/resumed.resume_evidence`
        ——同一次读数两处消费，不再重算（重算会多跑一次工作区 walk，还可能读到不同的现场）。
        **唯一例外**：`_commit_paused_resume` 里 Recovery **之后**的重读——那一处必须连同暂停
        事实一起再算一次（否则两条依据各自对着不同的事件流比；ADR-0048 D7）。
        """
        paused = latest_paused_run(events)
        if paused is None and isinstance(run_id, str):
            paused = pending_user_input_pause(events, run_id=run_id)
        if paused is None:
            raise BudgetConflict(
                "本会话最新逻辑 run 不在暂停态（可能已被恢复、已终结，或已被后续新 run "
                "取代）——expected_version 对应的暂停事实不存在；本请求未启动任何工作"
            )
        _user_input_answer_data(
            events, run_id=paused.run_id, paused=paused, answer=input_request,
            ask_user_timeout_seconds=self._settings.ask_user_question_timeout,
        )
        effective = validate_resume(
            paused, run_id=run_id, expected_version=expected_version,
            limits=limits, resume_basis=resume_basis,
            # `#317`：stuck 的三类依据由调用方现算后传进来（本函数是纯函数，不做
            # 任何观测）。**不转发 = 判据永远看不到现场证据**——那会把每一条依据都
            # 变成"无快照可比"的 409（fail-closed 到用不了），所以这一格必须传。
            resume_evidence=resume_evidence,
            # `#318`：session 维触发的暂停，"抬高"发生在 session durable 行上
            # （调用方已 CAS 成功）——validate_resume 据此豁免"必须点名 run 维"。
            session_ceiling_raised=session_ceiling_raised,
        )
        return paused, effective, resume_evidence

    def _launch_budget_from(self, paused, *, limits: RunLimits) -> LaunchRunBudget:
        """暂停事实 → 续跑执行的账本上下文（version 已 +1、consumed 沿用快照）。

        `limits` 是恢复后的**生效** ceiling 集合（四维，含未点名维度的沿用值）；
        "必须真能继续"的判定在 `validate_resume`（本层不重述）。
        """
        return LaunchRunBudget(
            version=paused.version + 1,
            limits=limits,
            consumed=paused.consumed,
            run_id=paused.run_id,
            turn_index=paused.turn_index,
        )

    async def _plan_paused_resume(
        self, *, session_id: str, run_id: str, expected_version: int,
        limits: RunLimits, resume_basis: str,
        input_request: Mapping[str, Any] | None = None,
        port: StuckEvidencePort | None = None,
        session_ceiling_raised: bool = False,
    ) -> LaunchRunBudget:
        """阶段一（锁内只读）：校验恢复声明并算出续跑账本，**不写任何东西**。"""
        async with self._resume_lock(session_id):
            events, integrity = await anyio.to_thread.run_sync(
                self._store.read_events_report, session_id
            )
            self._raise_if_event_log_corrupt(session_id, integrity)
            evidence = self._resume_evidence(events, run_id=run_id, port=port)
            paused, effective, _ = self._paused_resume_state(
                events, run_id=run_id, expected_version=expected_version,
                limits=limits, resume_basis=resume_basis, input_request=input_request,
                resume_evidence=evidence,
                session_ceiling_raised=session_ceiling_raised,
            )
            await self._assert_user_input_session_headroom(
                events, session_id=session_id, resume_basis=resume_basis,
            )
            if self._run_manager.get_active(session_id) is not None:
                # 暂停后"当前执行"已收口（task done），所以这里命中的是**并发**：
                # 另一个恢复请求刚 launch 完（它的新执行在途）。与既有语义同码（409）。
                raise ActiveRunConflict("session has an active run")
            return self._launch_budget_from(paused, limits=effective)

    async def _commit_paused_resume(
        self, *, session_id: str, run_id: str, expected_version: int,
        limits: RunLimits, resume_basis: str, fuse: LocalFuse,
        session_budget: SessionBudgetPort,
        input_request: Mapping[str, Any] | None = None,
        port: StuckEvidencePort | None = None,
        session_ceiling_raised: bool = False,
        runtime_builder: Callable[
            [LaunchRunBudget],
            Awaitable[tuple[Any, bool, ApprovalCallback | None | _InteractiveCallbackHolder]],
        ],
    ) -> tuple[
        LaunchRunBudget, Session, Any, bool,
        ApprovalCallback | None | _InteractiveCallbackHolder,
    ]:
        """阶段二：锁内重校验、必要 Recovery、Runtime 装配与恢复事件提交。

        阶段一与这里隔着工作目录对账和其他 await，因此必须重校验。锁内先重验 CAS，
        再执行可能追加事件的 Recovery 与 Runtime 装配，最后提交恢复事件；输家在拒绝前
        不会留下恢复副作用，也不会构造模型。同一把锁内没有其他恢复写者 ⇒ 同一版本至多
        一个成功者（AC-8 的进程内半边；跨进程由单写者部署保证，见 tracker 残余项）。

        **为什么在锁内重新加载聚合、并把这一枚交回调用方去 launch**：seq 计数器
        属于聚合实例（`Session._next_seq`），旁路追加和 runtime 必须使用刚重读的聚合；
        否则计数器可能落后，后续 append 会写出重复 seq（`_live_session` 的注释记录过
        这个形状：重复 seq 让会话不可 resume）。所以锁内重读 → 装配 → 追加恢复事实 →
        把同一枚聚合交给 runtime。
        """
        async with self._resume_lock(session_id):
            events, integrity = await anyio.to_thread.run_sync(
                self._store.read_events_report, session_id
            )
            self._raise_if_event_log_corrupt(session_id, integrity)
            evidence = self._resume_evidence(events, run_id=run_id, port=port)
            paused, effective, evidence = self._paused_resume_state(
                events, run_id=run_id, expected_version=expected_version,
                limits=limits, resume_basis=resume_basis, input_request=input_request,
                resume_evidence=evidence,
                session_ceiling_raised=session_ceiling_raised,
            )
            await self._assert_user_input_session_headroom(
                events, session_id=session_id, resume_basis=resume_basis,
            )
            needs_recovery = (
                detect_dangling(events)
                or detect_unterminated_runs(events)
                or await self._has_unreconciled_operations(session_id)
            )
            if needs_recovery:
                # 用户输入续跑需等 runtime 装配后做最后一次共享预算检查，再提交
                # session/resumed；否则恢复阶段会在预算拒绝前留下续跑事实。
                if resume_basis == RESUME_BASIS_USER_INPUT:
                    await self.recover(
                        session_id, defer_session_resumed=True,
                    )
                else:
                    # 其他恢复沿用 RecoveryCoordinator 的单段提交语义。
                    await self.recover(session_id)
                events = await anyio.to_thread.run_sync(
                    self._store.read_events, session_id,
                )
                # 重读之后**暂停事实与现场观测一起重算**：`#317` 的两条依据判的是
                # 「停下的那一刻 vs 请求这一刻」，只重算一边会让它们各自对着不同的
                # 事件流比（ADR-0048 D7）。
                evidence = self._resume_evidence(events, run_id=run_id, port=port)
                paused, effective, evidence = self._paused_resume_state(
                    events, run_id=run_id, expected_version=expected_version,
                    limits=limits, resume_basis=resume_basis, input_request=input_request,
                    resume_evidence=evidence,
                    session_ceiling_raised=session_ceiling_raised,
                )
                await self._assert_user_input_session_headroom(
                    events, session_id=session_id, resume_basis=resume_basis,
                )
            session = Session.load(
                self._store, session_id,
                workspace_registry=self._workspace_registry,
            )
            if (
                paused.reason == REASON_USER_INPUT
                and latest_paused_run(session.events) is None
            ):
                pending = _pending_user_input_request(
                    session.events, run_id=run_id,
                )
                if pending is None or pending.data.get("request_id") != paused.input_request_id:
                    raise BudgetConflict("待处理的 user_input 请求已变化")
                state = derive_run_budget(session.events, run_id)
                snapshot = await session_budget.snapshot()
                pause_data = build_pause_data(
                    reason=REASON_USER_INPUT,
                    trigger_dimension=TRIGGER_USER_INPUT,
                    version=state.version,
                    consumed=state.consumed,
                    limits=build_limits_snapshot(
                        run_limits=state.limits, local_fuse=fuse,
                        session_limits=snapshot.limits,
                    ),
                    continuation=deterministic_continuation(
                        events=session.events, run_id=run_id,
                        trigger_dimension=TRIGGER_USER_INPUT, limits=state.limits,
                        consumed=state.consumed, reason=REASON_USER_INPUT,
                        input_request_id=paused.input_request_id,
                    ),
                    closeout_source=CLOSEOUT_DETERMINISTIC,
                    input_request_id=paused.input_request_id,
                )
                pause_data["session"] = {
                    "version": snapshot.version,
                    "consumed": snapshot.consumed.as_projection(),
                }
                session.append(
                    RUN_PAUSED, pause_data,
                    run_id=run_id, step_id=pending.step_id,
                )
                paused, effective, evidence = self._paused_resume_state(
                    session.events, run_id=run_id,
                    expected_version=expected_version, limits=limits,
                    resume_basis=resume_basis, input_request=input_request,
                    resume_evidence=self._resume_evidence(
                        session.events, run_id=run_id, port=port,
                    ),
                    session_ceiling_raised=session_ceiling_raised,
                )
            launch_budget = self._launch_budget_from(paused, limits=effective)
            runtime, interactive, approval_callback = await runtime_builder(launch_budget)
            # Runtime 装配也会 await；兄弟 run 可能在此前消耗共享额度。这个检查
            # 必须紧邻答案与续跑事件提交，中间不再 await，保持“答题时重查”语义。
            await self._assert_user_input_session_headroom(
                session.events, session_id=session_id, resume_basis=resume_basis,
            )
            answer_data, answer_already_recorded = _user_input_answer_data(
                session.events, run_id=run_id, paused=paused, answer=input_request,
                ask_user_timeout_seconds=self._settings.ask_user_question_timeout,
            )
            if answer_data is not None and not answer_already_recorded:
                # #1356 AC6：批准计划 = 用户显式动作的一部分，切档与恢复 run 是**同一个
                # 原子动作**（对标 Claude Code 的 "approving a plan exits plan mode"）。
                # 顺序是硬要求：mode(normal) 的 seq 必须严格早于恢复 run 的任何事件
                # ——执行期第一个工具调用在放行时现派生 mode，必须已经读到 normal。
                # 与 #1193 的边界：那边禁的是**异常路径**自动回滚 mode（权限只收紧不
                # 自动放宽）；这里是用户点了"批准"，不是异常臂，两者不冲突。
                # 幂等：`answer_already_recorded` 的重放不重复写 mode 事件。
                # 审查 P4-1（知情接受）：这两次 append 之间有一个极窄的崩溃窗——
                # 若进程恰好死在这里，重试时 `answer_already_recorded` 仍为 False，
                # 会再落一条 mode(normal)。`effective_workflow_mode` 是 last-wins，
                # 功能无损；唯一受影响的是"批准恰好落一条 normal"的断言（无崩溃路径
                # 成立）。收敛方式（重放判定里也认 mode 事件）会动幂等语义，收益不抵
                # 风险，故不改。
                if (
                    answer_data["input_request_answer"].get("decision") == "approve"
                ):
                    append_workflow_mode_change(session, WorkflowMode.NORMAL)
                session.append(USER_MESSAGE, answer_data)
            # 用户输入续跑的 Recovery 延迟 SESSION_RESUMED 到上述最终预算检查之后。
            # 其他路径由 RecoveryCoordinator 写入；无 Recovery 时由 CAS 胜者写入。
            if (
                not needs_recovery
                or resume_basis == RESUME_BASIS_USER_INPUT
            ):
                session.append(SESSION_RESUMED, {})
            session.append(
                RUN_RESUMED,
                build_resume_data(
                    from_pause_seq=paused.pause_seq,
                    previous_version=paused.version,
                    version=paused.version + 1,
                    limits=build_limits_snapshot(
                        run_limits=effective,
                        local_fuse=fuse,
                    ),
                    consumed=paused.consumed,
                    resume_basis=resume_basis,
                    # `#317`：stuck 恢复必须记下"哪一条依据放行了它"（ADR-0048 D7）。
                    # 判据与校验是同一份（`stuck_resume_evidence`）——这里只是把它的
                    # 结论落盘；非 stuck 暂停返回 None ⇒ 载荷与旧形状逐字相同。
                    resume_evidence=stuck_resume_evidence(
                        paused, resume_basis=resume_basis, evidence=evidence,
                    ),
                ),
                # 同一 run_id（`03 §3.4` 不变量：恢复沿用同一逻辑 run）。
                # 不给 step_id：暂停/恢复是生命周期刻度，沿用的仍是原 run 的
                # 步号空间（下一次 model/* 自己按 step_base 续号）。
                run_id=paused.run_id,
            )
            return launch_budget, session, runtime, interactive, approval_callback

    async def _assert_user_input_session_headroom(
        self, events: list, *, session_id: str, resume_basis: str,
    ) -> None:
        if resume_basis != RESUME_BASIS_USER_INPUT:
            return
        snapshot = await self._stores.delegation_tree_ledger.get_session_budget(
            session_budget_key(events, session_id=session_id)
        )
        if snapshot is None:
            raise BudgetConflict(
                "Shared session budget snapshot is unavailable; cannot resume this run."
            )
        if not session_resume_headroom_ok(
            consumed=snapshot.consumed, limits=snapshot.limits,
        ):
            raise BudgetConflict(
                "Shared session budget no longer has room for same-run continuation."
            )

    async def resume_ask_user_timeout(
        self, session_id: str, *, request_id: str,
    ) -> ExpireOutcome:
        """#1220/#1320 临时接缝：服务端超时到点 → 触发一次 `ask_user` 超时恢复。

        W-12 登记协议（#356 中 DEFER 的部分）落地后随 `AskUserTimeoutDriver` 一并删除
        （清单见 `web/ask_user_timeout_driver.py` 模块 docstring）。

        到点判定在 `web/ask_user_timeout_driver.py`（#1320：服务端 durable 计时，
        不看 WS 连接数）；本方法
        是**权威守卫**——发起前重读事件流，仅当最新逻辑 run 仍暂停在该 `request_id` 的
        未答复 `ask_user` 上才恢复。恢复走既有 `resume_and_launch`
        （`resume_basis='user_input'` + `{request_id, timeout:true}`），由它注入
        "用户在 N 分钟内未回答…"到底层消息且**不写任何 answer**。

        返回 :class:`ExpireOutcome` 供驱动分流（#1220 复审 A2）：
        - `RESOLVED`：已答复 / 整卡跳过 / 已终结 / 请求已变（零副作用，无需再试）；
        - `RETRY`：可重试失败（共享预算无位 / 并发冲突）——驱动据此保留计时并下个窗口
          重试，而不是永久丢弃该提问的超时；
        - `RESUMED`：恢复已发起。
        并发（多个连接同时到点）由 `resume_and_launch` 的会话锁 + CAS 串行化，输家拿到
        `ActiveRunConflict` 等 → 这里按 `RETRY` 返回（不是错误）。
        """
        events = await anyio.to_thread.run_sync(self._store.read_events, session_id)
        if pending_ask_user_request_id(events) != request_id:
            return ExpireOutcome.RESOLVED
        paused = latest_paused_run(events)
        if paused is None:
            run_id = latest_run_id(events)
            if run_id is not None:
                paused = pending_user_input_pause(events, run_id=run_id)
        if (
            paused is None
            or paused.reason != REASON_USER_INPUT
            or paused.input_request_id != request_id
        ):
            return ExpireOutcome.RESOLVED
        try:
            await self.resume_and_launch(
                session_id=session_id,
                resume_run_id=paused.run_id,
                expected_version=paused.version,
                resume_basis=RESUME_BASIS_USER_INPUT,
                input_request={"request_id": request_id, "timeout": True},
            )
        except (BudgetConflict, BudgetRejection, ActiveRunConflict):
            return ExpireOutcome.RETRY
        except SessionNotFound:
            # 会话已不存在——终态，无需再试（read_events 已会返回空 ⇒ 上面已 RESOLVED；
            # 这里是并发删除的兜底）。
            return ExpireOutcome.RESOLVED
        return ExpireOutcome.RESUMED

    # ── 重连续传 ─────────────────────────────────────────────────────

    async def stream_reconnect(
        self, *, session_id: str, after_seq: int = -1, max_replay_events: int = 1000
    ) -> StreamReconnectHandle:
        """重连续传（原 GET /stream）：重放 durable 事件 + 接上在途流。

        返回 StreamReconnectHandle，调用方（Web 层）用它组装 SSE 帧。
        不启动新 run，不 mutate session。
        """
        self._validate_session_id(session_id)
        events = await anyio.to_thread.run_sync(
            self._store.read_events, session_id
        )
        if not events:
            raise SessionNotFound(f"session '{session_id}' not found")
        latest_seq = events[-1].seq

        # 先订阅后取游标（无缝无重复）
        run = self._run_manager.get_active(session_id)
        subscriber = run.subscribe() if run is not None else None
        replay_upto = run.last_enqueued_seq if run is not None else latest_seq

        return StreamReconnectHandle(
            events=events,
            run=run,
            subscriber=subscriber,
            replay_upto=replay_upto,
            latest_seq=latest_seq,
        )

    async def stream_follow(
        self, *, session_id: str, after_seq: int = -1,
    ) -> StreamFollowHandle:
        """opt-in 会话级订阅（`GET /stream?follow=1`，`#1014` A-opt）。

        与 `stream_reconnect` 的区别：**不**只接在途 run 的 live 流，而是注册一个
        **跨 run 存活**的会话级订阅者（`RunManager.subscribe_session`）——run 起来时
        经既有的 `Session.add_listener` 通道（`ManagedRun._fanout`）多扇出一路，run
        收尾后连接保持，下一轮 run 的帧照常到达。调用方（Web 层）据此在重放后**不收流**。

        先订阅后取游标（与 `stream_reconnect` 同一条纪律）：订阅先于读盘，保证
        「订阅与读盘窗口内入队」的事件既在重放里、又在队列里（端点按 seq 幂等去重）。
        读盘失败（会话不存在 / 非法 id）时**先退订**再抛，不留孤儿订阅者。
        """
        self._validate_session_id(session_id)
        follower = self._run_manager.subscribe_session(session_id)
        try:
            events = await anyio.to_thread.run_sync(
                self._store.read_events, session_id
            )
            if not events:
                raise SessionNotFound(f"session '{session_id}' not found")
        except BaseException:
            self._run_manager.unsubscribe_session(session_id, follower)
            raise
        return StreamFollowHandle(
            events=events,
            follower=follower,
            latest_seq=events[-1].seq,
        )

    # ── 续聊（Phase Multiturn T2 / PRD §5.3）──────────────────────

    def _reconcile_workspace_binding(
        self, session_id: str, persisted_cwd: str, events: list,  # list[SessionEvent]
    ) -> None:
        """durable cwd 与沙箱映射 / 进程内 cache 的机械对账（#266）。

        注册表侧有两条记录（持久映射 + 进程内 cache），**两条都要对账**——只看一条会
        漏掉另一种形态：cache 与 cwd 一致、映射却指向别处时，进程一重启就会换到另一个
        目录。只读对账，不实例化 Sandbox（那会 mkdir）。

        两类**按设计就不同**的会话不在对账范围：

        - 无 cwd 锚的历史遗留会话（调用方在进入本方法前已分流）；
        - fork 子会话：cwd 锚记的是**项目归属**（父的目录），映射是 copy-on-fork 的
          副本目录（ADR-0017 决策 5 / `test_session_cwd.py::TestForkInheritance`）。
          真机上 3 条 fork 子会话正是这个形状——判成冲突等于让它们再也无法续聊。
          未完成的 fork（`fork/in-progress` 无 `session/forked`，#555）不豁免：
          冲突是 fork 中断的后续状态，类型化失败里给 fork 专属处置指引。

        冲突为什么必须类型化失败（不静默选边）单点在 `WorkspaceBindingConflict` 的
        docstring，这里不重复（§16.1）。
        """
        registry = self._workspace_registry
        if registry is None:
            return
        disagreeing = [
            root
            for root in registry.recorded_workspace_roots(session_id)
            if root != persisted_cwd
        ]
        if not disagreeing:
            return
        if any(event.type == SESSION_FORKED for event in events):
            return
        if any(event.type == FORK_IN_PROGRESS for event in events):
            # #555：有意图标记、无 session/forked = 一次没完成的 fork（启动扫描
            # 已回收其暂存/工作区残留）。这不是"绑定漂移"，是 fork 中断的后续
            # 状态——child 没有可用历史，修复方向是删除后从父会话重新 fork，
            # 不是让用户去改映射。
            raise WorkspaceBindingConflict(
                f"session '{session_id}' 是一次未完成的 fork"
                f"（有 fork/in-progress 标记、无 session/forked，"
                f"session/started.cwd={persisted_cwd}，"
                f"沙箱登记={', '.join(disagreeing)}）。"
                "该会话没有可用历史、不能续聊——请删除该会话后从父会话重新 fork。"
            )
        raise WorkspaceBindingConflict(
            f"session '{session_id}' 的工作目录绑定冲突："
            f"session/started.cwd={persisted_cwd}，"
            f"沙箱登记={', '.join(disagreeing)}。"
            "两侧不一致时拒绝续聊（不静默选边、不覆盖映射）——"
            "请核对并修正映射文件或会话日志后重试。"
        )

    def _live_session(self, session_id: str) -> Session | None:
        """在途 run 持有的 Session 聚合（seq 计数器与 listener 都是活的）；无则 None。

        旁路追加必须优先用它：两个 Session 实例各自从同一磁盘快照推算 seq 会撞号
        （run 的内存计数器看不到旁路追加，写出重复 seq 让会话不可 resume），且
        run 的 listener 在册才能把旁路事件实时广播给 SSE/WS 订阅者。
        """
        active = self._run_manager.get_active(session_id)
        return active.session if active is not None else None

    def _append_session_event(
        self, session_id: str, event_type: str, **data: object
    ) -> None:
        """追加 typed 事件（queue / steer 路径共用 helper）。

        在途 run 存在时走 ``_live_session``；否则走 ``Session.append_event``
        （只 append，不做 resume 的 dangling 修复 / ``session/resumed``，不变量 #7）。
        """
        live = self._live_session(session_id)
        if live is not None:
            live.append(event_type, dict(data))
            return
        Session.append_event(self._store, session_id, event_type, dict(data))

    async def _apply_write_with_conflict_retry(
        self,
        session_id: str,
        existing: list[SessionEvent],
        callback: Callable[[Session], T],
    ) -> T:
        """非 live 写路径的统一 seq 冲突编排（BUG-011 语义单点）。

        三个非 live 命令写路径（``change_model`` / ``change_permission_mode`` /
        ``_apply_task_handler``）曾逐字复制过这一段：优先用**在途 run 持有的聚合**
        （seq 计数器与 listener 都是活的，见 ``_live_session``）；没有在途 run 就
        「读快照 → 取号 → append」，而这一步不是原子的——并发写者（真机现场是模型项
        被双击的两个请求）可能在本请求读完之后落盘同号，此时 store 的 seq
        守卫拒写。重读快照并**重跑整个 callback** 即可拿到新号：``from_*`` 与
        handler 的 version/CAS 判定随之基于新快照重算，不会只重试最后一条
        append（Marten ``FetchForWriting`` 同款：命令以新流版本重建待追加结果）。

        ``existing`` 是**调用方读好的当前快照**（三个命令的业务前置检查本就要它），
        重试时由本方法重读。顺序即契约，三条都不是实现细节：

        1. **每轮先查 live**——在途聚合由事件循环串行化、且该聚合不可重建，不重试；
        2. 非 live 下**空快照是 404**（``SessionNotFound``）——重试期间会话可能消失；
        3. ``validate_event_seq`` 在写入 ``try`` **之外**：读时损坏是**终态** 409
           （日志已坏、重读同一文件无用），不能被下面的 ``except`` 当成可重试的写时
           冲突吞掉（Kurrent/EventStoreDB 的 ``WrongExpectedVersionException`` 只
           覆盖写时冲突，损坏日志走它自己的 fail-closed 出口）。

        业务前置检查（模型可解析、权限档合法、挂起审批、TaskOutcome 与成功后的
        progress 刷新）留在各命令原处——本方法只管「在正确的聚合上执行 callback，
        撞号就有界重跑」，不替调用方决定写什么。

        与 #1024 的两层重试**不叠加**：本方法构造的聚合从未 ``deliver_to_runtime()``
        ⇒ store 的 ``allocate`` 快照门保持关闭、撞号仍 fail-closed 拒写，这里的
        3 次重试不会被 store 的锁内改号静默吞掉（两层覆盖不同面：store 管「同号
        拒写」，本方法管「调用方在自己的命令边界重读重算」）。

        调用面：**直接**调用它的是上面三条命令；另有 ``progress_resolve_external_edit`` /
        ``record_evidence`` / ``task_definition`` / ``task_acceptance`` /
        ``task_acceptance_revision`` / ``task_acceptance_release`` / ``task_verification``
        经 ``_apply_task_handler`` 落到同一编排点（公开命令共 9 条）。
        """
        attempts_left = _WRITE_CONFLICT_ATTEMPTS
        while True:
            attempts_left -= 1
            live = self._live_session(session_id)
            if live is not None:
                return callback(live)
            if not existing:
                raise SessionNotFound(f"session '{session_id}' not found")
            validate_event_seq(session_id, existing)  # 判据 owner：session 模块
            try:
                return callback(Session(session_id, self._store, existing))
            except SeqConflict:
                if attempts_left <= 0:
                    raise
                existing = await anyio.to_thread.run_sync(
                    self._store.read_events, session_id
                )

    async def _queue_incoming_message(
        self, *, session_id: str, content: str,
        revoke_fact_id: str | None,
        refutes_event_id: str | None,
        protected_facts: list[dict[str, Any]] | None,
        remember_as_procedural_rule: bool,
        user_input_metadata: dict[str, Any],
    ) -> QueuedMessage:
        """入队（FIFO）+ 写 MESSAGE_QUEUED——活跃 run 分支与 #560-A 竞态回退共用。

        两条路径到达时 run 都已在途：append 经 `_append_session_event` 优先走
        live 聚合（旁路追加自算 seq 会与 run 的内存计数器撞号，见
        `_live_session` 的注释），事件实时广播给在途订阅者。
        """
        queued = await self._message_queues.enqueue(
            session_id=session_id, content=content, created_at=_utc_now_iso(),
            revoke_fact_id=revoke_fact_id,
            refutes_event_id=refutes_event_id,
            protected_facts=protected_facts,
            remember_as_procedural_rule=remember_as_procedural_rule,
            # #823 / MM-02：附件引用随排队项一起留（投递时会带进新的 user/message）。
            attachments=user_input_metadata.get("attachments"),
            # #1359 阶段 3：来源随排队项落盘（重启重建时靠它恢复 goal 语义）。
            origin=user_input_metadata.get("origin"),
        )
        self._append_session_event(
            session_id, MESSAGE_QUEUED,
            queue_id=queued.queue_id,
            content=content,
            **user_input_metadata,
        )
        return queued

    async def _resolve_attachment_refs(
        self, session_id: str, attachment_ids: list[str],
    ) -> list[dict[str, Any]]:
        """校验附件 id 并解析成事件引用数组（#823 / MM-02）。

        逐条校验：形态（`sha256:<64hex>`）→ **本会话上传过**（别的会话 / 从未上传一律
        拒绝）→ 字节可读且能解析出尺寸。任一条不成立抛
        `AttachmentReferenceInvalid`（HTTP 422）。返回**去重保序**的引用 dict 列表。

        归属判据用 `load_uploaded_bytes` 而不是 `load_bytes`（#830 D1）：字节对象
        现在是全局内容寻址的（fork 出的子会话要读得回继承的引用），"读得到"不再等于
        "属于本会话"——本会话上传时会落一条会话回执（hardlink），归属只看它。
        """
        from agent_harness.attachments import (
            STORAGE_UNAVAILABLE_MESSAGE,
            AttachmentError,
            detect_image,
            image_reference,
            message_images_too_large_message,
            resolve_image_limits,
            too_many_images_message,
        )
        from agent_harness.storage.artifact import BYTE_ARTIFACT_ID_PATTERN

        store = self._artifact_store_for(session_id)
        limits = resolve_image_limits(self._settings)
        refs: list[dict[str, Any]] = []
        seen: set[str] = set()
        for attachment_id in attachment_ids:
            if not isinstance(attachment_id, str) or not BYTE_ARTIFACT_ID_PATTERN.fullmatch(
                attachment_id
            ):
                raise AttachmentReferenceInvalid(
                    "attachment_id 必须形如 sha256:<64 位小写十六进制>："
                    f"{attachment_id!r}"
                )
            if attachment_id in seen:
                continue
            if store is None:
                raise AttachmentReferenceInvalid(STORAGE_UNAVAILABLE_MESSAGE)
            try:
                blob = await store.load_uploaded_bytes(attachment_id)
            except KeyError as error:
                raise AttachmentReferenceInvalid(
                    f"本会话未上传过该附件 {attachment_id!r}"
                    "（不存在，或属于别的会话）"
                ) from error
            data = blob.content
            if not data:
                raise AttachmentReferenceInvalid(f"附件 {attachment_id!r} 字节为空")
            try:
                detected = detect_image(
                    data,
                    max_pixels=limits.max_image_pixels,
                    max_dimension=limits.max_image_dimension,
                    allowed_media_types=limits.media_types,
                )
            except AttachmentError as error:
                raise AttachmentReferenceInvalid(
                    f"附件 {attachment_id!r} 字节无法解析为图片：{error}"
                ) from error
            seen.add(attachment_id)
            # #823 / MM-02（B6）+ #939 M-27：不写 `name`——发送端点只收 id 列表，
            # 上传回执的展示名未持久化，**没有回传信道**捎带过来（不是"字段恒缺省"，
            # CLI `--image <path>` 走同一份 `image_reference` 时是真的带名字的）。
            # 事件引用数组的 `name` 因此可选（AC1），前端据缺省回落显示。
            # 形状单源 = `attachments.admission.image_reference`（CLI `--image` 同一份）。
            refs.append(
                image_reference(
                    attachment_id,
                    detected.media_type,
                    size=blob.size,
                    width=detected.width,
                    height=detected.height,
                )
            )
        # #824 / MM-03（AC1）：聚合上限——单条消息的图片**数量**与**总字节**。
        # 数量是"一条消息"的属性（上传端点看不到），总字节是引用集之和；两者都只在
        # 发送端点可判。整条路径是**纯读**（load_bytes / detect 均无写），超限在任何
        # 落盘之前拒绝 ⇒ 零事件、零存储残留。单张图字节/像素/边长的上限由上传端点
        # 在保存前判（`web/attachments.py`），与本层互补、不重复。
        if len(refs) > limits.max_images_per_message:
            raise TooManyAttachments(
                too_many_images_message(limits.max_images_per_message, len(refs))
            )
        total_bytes = sum(ref["bytes"] for ref in refs)
        if total_bytes > limits.max_message_image_bytes:
            raise AttachmentMessageTooLarge(
                message_images_too_large_message(
                    limits.max_message_image_bytes, total_bytes
                )
            )
        return refs

    async def send_message(
        self,
        *,
        session_id: str,
        content: str,
        mode: str = "queue",
        local_max_agent_turns: int | None = None,
        amend: AmendOptions | None = None,
        supersedes_seq: int | None = None,
        queue_id: str | None = None,
        revoke_fact_id: str | None = None,
        refutes_event_id: str | None = None,
        protected_facts: list[dict[str, Any]] | None = None,
        remember_as_procedural_rule: bool = False,
        # #823 / MM-02：附件 id 列表（内容寻址 `sha256:<hex>`）。None/空 = 纯文本，
        # 既有行为逐字不变。本票只校验"id 存在且属本会话"，不做上限聚合与视觉门禁
        # （那是 MM-03）——视觉与否由投影层按当前模型能力决定。
        attachments: list[str] | None = None,
        run_max_agent_turns_total: int | None = None,
        run_max_model_requests: int | None = None,
        run_max_total_tokens: int | None = None,
        run_max_cost_usd: Decimal | str | float | None = None,
        run_deadline_at: Any = None,
        run_tool_call_limits: Mapping[str, Any] | None = None,
        session_max_agent_turns_total: int | None = None,
        session_max_model_requests: int | None = None,
        session_max_total_tokens: int | None = None,
        session_max_cost_usd: Decimal | str | float | None = None,
        session_deadline_at: Any = None,
        session_tool_call_limits: Mapping[str, Any] | None = None,
        session_max_delegations: int | None = None,
        session_expected_version: int | None = None,
    ) -> SendMessageResult:
        """续聊消息入口（统一 CLI / Web 续聊路径）。

        双模式（PRD 锁定决策 D-7）：

          * ``mode="queue"``（默认）：
              - idle（无在途 run）→ ``resume_and_launch`` 拉起新 run，返回
                ``SendMessageResult(status="launched", ...)``；Web 层据此打开
                SSE 流（同创建端点语义，PRD D-10）。
              - 活跃 run → 入队等下个 run 自然消费，写一条 ``MESSAGE_QUEUED``
                SessionEvent，返回 ``status="queued"``。
          * ``mode="steer"``：仅在途 run 时合法——注册 SteerRequest，写
            ``STEER_REQUESTED`` 事件，返回 ``status="steered"``；无在途 run →
            ``SteerTargetNotFound``（409）。

        编辑语义（ADR-0030 §4.4，两个可选字段，默认 None = 现有行为逐字不变）：

          * ``queue_id``——本条内容**替换**某条排队项：先取消旧项
            （``QUEUE_CANCELLED``），再按 mode 投递新内容。排队项的编辑不需要新
            事件类型：cancel(旧) + queued(新) 已足够表达，前端按 queue_id 过滤。
          * ``supersedes_seq``——本条内容**取代** seq 为它的那条 user/message 及其
            整轮（只改投影，不改历史事件，D3）。目标必须是本会话最新一条非注入的
            用户消息，否则 ``SupersedeTargetInvalid``（409）。

        顺序硬约束（§4.4）：**先投递 B、后写 ``message/superseded``**。若在两步之间
        崩溃，最坏结果是"B 未投递、A 已被取代"（该轮为空，用户看得见、可重发）；
        反过来则会得到"A 被取代但 B 从未被接受"——用户无从恢复。

        staged amend 字段透传给 ``resume_and_launch``（idle 分支），
        与 create 路径对齐。默认 None = 当前行为不变。

        local fuse（#308）：与 amend 同一条纪律——**只有 idle → launched 才消费**生效值
        （`11 §6.1` 把 budget 挂在"idle 会话消息启动"上）；在途 run 的 queued 消息与
        steer 只跑**判定**、丢弃生效值（为什么判定照跑见下方解析点的注释）。

        run 作用域（`#312` 建账本 / `#313` 扩到四维 / `#315` 加 deadline）：四个
        `run_max_*` 与 `run_deadline_at` 同一条纪律——只有 idle → launched 才消费
        （它们是**新 run** 的初始 ceiling）。注意本入口
        **不**做同 run 续跑：一条用户消息就是一段新任务（同 run 续跑走 `/resume`
        且**不带** task）。"排队输入不被自动接力"由 RunManager 的暂停抑制保证（R4）
        ——暂停后不会因为这里排了队就自己开新 run。

        不抢断、不改写历史事件（不变量 #3 / #22）；queue 与 steer 的消费由
        run 边界（``on_run_terminal``）/ runtime 循环头驱动，本方法只做注册与
        durable 记录。
        """
        if remember_as_procedural_rule and not content.strip():
            raise ValueError("remember_as_procedural_rule requires non-blank user content")
        self._validate_session_id(session_id)
        if not await self.has_session(session_id):
            raise SessionNotFound(f"session '{session_id}' not found")

        current_events = await anyio.to_thread.run_sync(
            self._store.read_events, session_id
        )
        _raise_if_pending_user_input(current_events, resume_action="再发送新消息")
        try:
            normalized_protected_facts = validate_user_protected_fact_annotations(
                content, [] if protected_facts is None else protected_facts
            )
        except ValueError as error:
            raise ProtectedFactReferenceInvalid(str(error)) from error

        user_input_metadata: dict[str, Any] = {
            key: value
            for key, value in (
                ("revoke_fact_id", revoke_fact_id),
                ("refutes_event_id", refutes_event_id),
            )
            if value is not None
        }
        if normalized_protected_facts:
            user_input_metadata["protected_facts"] = normalized_protected_facts
        if remember_as_procedural_rule:
            user_input_metadata["remember_as_procedural_rule"] = True
        if user_input_metadata:
            events = await anyio.to_thread.run_sync(
                self._store.read_events, session_id
            )
            try:
                validate_user_fact_links(
                    events,
                    {"content": content, **user_input_metadata},
                    session_id=session_id,
                    require_active_revocation=True,
                )
                current_facts = {
                    fact.fact_id: fact
                    for fact in derive_protected_facts(events)
                }
                for annotation in normalized_protected_facts:
                    supersedes_id = annotation.get("supersedes_fact_id")
                    if supersedes_id is None:
                        continue
                    superseded = current_facts.get(supersedes_id)
                    if (
                        superseded is None
                        or superseded.status != "active"
                        or superseded.type != annotation["fact_type"]
                    ):
                        raise ValueError(
                            "supersedes_fact_id must reference an active fact of the same type"
                        )
            except ValueError as error:
                raise ProtectedFactReferenceInvalid(str(error)) from error

        # 第 1 步续（#823 / MM-02）：附件引用校验——id 形态 / 存在性 / 字节可读，
        # 全是**纯读**（不发写），与上面的取代/预算校验同一条"先校验后落盘"纪律。
        # 事件只带引用（`kind/attachment_id/media_type/bytes/width/height`），字节
        # 已由上传端点内容寻址落盘（persist-before-event）——此处读回并复核尺寸。
        #
        # #824 / MM-03：在途 run 的判定提前到这里——视觉门禁（AC4）要按"本条消息最终
        # 由哪个模型投影"判定：idle 的 queue 消息会消费 `amend.model`（一次性模型覆盖，
        # 会被 `resume_and_launch` 持久化成会话模型），在途 run 的 queued 消息与 steer
        # 则丢弃 amend（模型不变）。提前读一次即拿到该事实，且仍在任何写（cancel_queue /
        # append）之前——被拒请求零副作用。
        active_run = self._run_manager.get_active(session_id)
        if attachments:
            resolved_refs = await self._resolve_attachment_refs(session_id, attachments)
            if resolved_refs:
                # #824 / MM-03（AC4，PRD D6 "不信任客户端"）：服务端权威视觉门禁。所选
                # （或本条一次性覆盖的）模型不支持视觉却附图 → 422，零落盘。投影层的
                # 占位符降级（AC5/AC6）兜住"发送后 fallback 到非视觉模型"的场景，二者
                # 构成双保险。
                #
                # 生效模型口径：`amend` **只有 idle 的 queue 消息会消费**（下方 idle 分支
                # 经 `resume_and_launch` 持久化 `amend.model`）；在途 run 的 queued 消息与
                # steer 丢弃 amend ⇒ 用会话当前模型。本条件必须与 amend 的真实消费点
                # （`resume_and_launch`/`amend_with_session_model`）同源同改。
                amend_model = (
                    amend.model
                    if (amend is not None and mode == "queue" and active_run is None)
                    else None
                )
                if not self._supports_vision_for_request(current_events, amend_model):
                    raise ModelDoesNotSupportImages(
                        "当前所选模型不支持图片输入，不能发送带图片的消息；"
                        "请改选支持视觉的模型，或去掉附图。"
                    )
                user_input_metadata["attachments"] = resolved_refs

        # 第 1 步：**纯读/纯函数**校验全部先于任何落盘（本方法的顺序纪律）。
        # 取代校验是纯读，预算判定是纯函数；`cancel_queue` 会写 queue/cancelled，所以
        # 两者都必须在它之前——否则一个被拒请求会先毁掉用户的排队项（"旧项被取消 +
        # 新内容按 mode 投递"只剩前半句）。queue_id 与 supersedes_seq 可同传（取代一条
        # 已落盘消息、取消一条排队项是两个独立合法动作）；**取代校验在任何分支下都必须
        # 跑**——P2 审查缺口：原 elif 会因同传 queue_id 而跳过校验，第 3 步照样写
        # superseded 事件，客户端可借排队项捎带绕过 D8。
        if supersedes_seq is not None:
            await self._assert_supersedable(session_id, supersedes_seq)

        # local fuse（#308）判定：**与分支无关**（同一条解析函数、同一个档位来源），形状
        # 错误 / 越权两档拒绝都在任何工作开始前发生。判定不看运行态是刻意
        # 的：否则同一份请求体在 idle 会话上 422、在活跃 run 上 200（queued），客户端没法
        # 预期，复核者读到的状态码取决于"此刻有没有 run"。
        # 生效值在这里**丢弃**：idle 分支由 `resume_and_launch` 再解析一次（同一纯函数、
        # 同一输入 ⇒ 同值），生效值只有一个消费点。
        resolve_local_fuse(
            deployment=self._settings.local_max_agent_turns,
            profile=_profile_turn_ceiling(amend),
            request=local_max_agent_turns,
        )

        # #1191（Phase 2）：非会话级注解（project/global）在这里**纯读校验**——
        # 位置在全部纯读校验之后、任何落盘之前：project scope 解析不出项目键即
        # 422（票面 §六.2 逐字文案），零副作用。真正的登记挪到**所有写成功之后**
        # （见方法尾部）：先落消息事件（= 审计留痕，`user_input_metadata["protected_facts"]`），
        # 事件写成功才登记规则层——否则一个被拒的 launch/steer 会把项目/全局级约束
        # 静默写进**所有**会话（审查 finding C4）。会话级注解不在此处落任何东西——
        # 它仍由消息事件承载，行为逐字不变。
        #
        # `mode` 不再是登记门槛（审查 finding C5）：`mode=="steer"` 带 scope 同样登记，
        # 否则会出现"200 steered 却什么也没登记"的静默假受理。登记时机（写成功之后）
        # 天然排除 steer 目标不存在等被拒分支。
        scoped_annotations = [
            annotation
            for annotation in normalized_protected_facts
            if annotation.get("scope") in _SCOPED_SCOPE_VALUES
        ]
        scoped_project_key: str | None = None
        if scoped_annotations:
            # 装配检查是纯读的：放在写之前，避免"消息事件/steer 已落盘、规则层却因
            # 未装配而 500"的半成功（重审 finding：写后失败的残余面尽量收窄）。
            self._require_scoped_store()
            # 写前校验用**纯读**口径：被拒（如 SteerTargetNotFound）不留任何写。
            scoped_project_key = await self._session_project_key(
                session_id, current_events
            )
            if (
                any(a["scope"] == ConstraintScope.PROJECT.value for a in scoped_annotations)
                and scoped_project_key is None
            ):
                raise ProjectKeyUnavailable(
                    "当前会话不在 git 仓库内，无法登记项目级约束"
                )

        if queue_id is not None:
            await self.cancel_queue(session_id=session_id, queue_id=queue_id)

        if mode == "steer":
            if active_run is None:
                # #1324：这条拒绝是**设计内**的（前端收到后改投 queue 并成功），
                # 但它此前在全链路没有归因记录——现场只能看到"一次 409 被吞掉"。
                # 字段按票面 AC2(a) 固定：异常类型 + session_id + run_id。此处
                # `active_run is None` 正是判据本身 ⇒ run_id 诚实地是 None
                # （没有在途 run），不拿别的 id 顶替。
                # 复审补 `queue_id` 维度：`cancel_queue` 在本判定之前执行，两种
                # 副作用面（带 queue_id ⇒ 排队项已被取消；不带 ⇒ 无副作用）此
                # 前日志逐字相同、无法区分。`queue_id=None` 即"无排队项被取消"。
                logger.warning(
                    "steer 打空被拒（SteerTargetNotFound）：session=%s run_id=None "
                    "queue_id=%s reason=no_active_run",
                    session_id,
                    queue_id,
                )
                raise SteerTargetNotFound(
                    "steer requires an active run; use mode='queue' to enqueue"
                )
            # run_id 可能尚未落盘（launch 与 run/started 之间）——等一小会儿，
            # 拿不到就登记 None：runtime 侧对"run_id 未知"的 steer 一律丢弃
            # （不会注入错误的 run），该请求仍会被终态驱动当普通输入投递。
            steer_req = await self._message_queues.register_steer(
                session_id=session_id,
                content=content,
                run_id=await active_run.wait_run_id(),
                created_at=_utc_now_iso(),
                revoke_fact_id=revoke_fact_id,
                refutes_event_id=refutes_event_id,
                protected_facts=normalized_protected_facts or None,
                remember_as_procedural_rule=remember_as_procedural_rule,
                attachments=user_input_metadata.get("attachments"),
            )
            self._append_session_event(
                session_id, STEER_REQUESTED,
                steer_id=steer_req.steer_id,
                content=content,
                run_id=steer_req.run_id,
                **user_input_metadata,
            )
            result = SendMessageResult(status="steered", steer_request=steer_req)
        elif active_run is None:
            # idle → 直接拉起新 run（同 resume 路径）。判 idle（上方 get_active）
            # 与 launch 之间没有互斥（#560-A TOCTOU）：另一入口（并发 /messages、
            # 终态接力、flush）可能刚把会话变忙——输家捕获 ActiveRunConflict 后
            # 回退入队，而不是 409 丢正文（"活跃 run → 入队"才是 queue 语义的
            # 承诺，调用方无法区分"真忙"和"差几微秒没抢赢"；与 ADR-0030 §4.7
            # 终态驱动侧同一模式）。此刻 run 已在途，入队经 `_append_session_event`
            # 优先走 live 聚合（seq 计数器一致）。回退即 queued 语义：本次请求的
            # budget/run 作用域生效值照纪律丢弃（只有 idle → launched 才消费）。
            try:
                launched = await self.resume_and_launch(
                    session_id=session_id, task=content,
                    user_input_metadata=user_input_metadata or None,
                    local_max_agent_turns=local_max_agent_turns,
                    amend=amend,
                    run_max_agent_turns_total=run_max_agent_turns_total,
                    run_max_model_requests=run_max_model_requests,
                    run_max_total_tokens=run_max_total_tokens,
                    run_max_cost_usd=run_max_cost_usd,
                    run_deadline_at=run_deadline_at,
                    run_tool_call_limits=run_tool_call_limits,
                    # `#318`：session 作用域与 run 作用域同一纪律——只有 idle → launched
                    # 才消费；但 session 账行跨 run 存续，点名 = 对 durable 行的 CAS 更新
                    # （session_expected_version 必带，判定在 resume_and_launch）。
                    session_max_agent_turns_total=session_max_agent_turns_total,
                    session_max_model_requests=session_max_model_requests,
                    session_max_total_tokens=session_max_total_tokens,
                    session_max_cost_usd=session_max_cost_usd,
                    session_deadline_at=session_deadline_at,
                    session_tool_call_limits=session_tool_call_limits,
                    session_max_delegations=session_max_delegations,
                    session_expected_version=session_expected_version,
                )
            except ActiveRunConflict:
                queued = await self._queue_incoming_message(
                    session_id=session_id, content=content,
                    revoke_fact_id=revoke_fact_id,
                    refutes_event_id=refutes_event_id,
                    protected_facts=normalized_protected_facts or None,
                    remember_as_procedural_rule=remember_as_procedural_rule,
                    user_input_metadata=user_input_metadata,
                )
                result = SendMessageResult(status="queued", queued_message=queued)
            else:
                result = SendMessageResult(
                    status="launched",
                    session=launched.session,
                    run=launched.run,
                    subscriber=launched.subscriber,
                    local_fuse=launched.local_fuse,
                )
        else:
            # 活跃 run → 入队（FIFO）+ 写 MESSAGE_QUEUED。
            queued = await self._queue_incoming_message(
                session_id=session_id, content=content,
                revoke_fact_id=revoke_fact_id,
                refutes_event_id=refutes_event_id,
                protected_facts=normalized_protected_facts or None,
                remember_as_procedural_rule=remember_as_procedural_rule,
                user_input_metadata=user_input_metadata,
            )
            result = SendMessageResult(status="queued", queued_message=queued)

        # 第 3 步（§4.4）：B 已经登记成功，现在才宣告 A 被取代。
        if supersedes_seq is not None:
            self._append_session_event(
                session_id, MESSAGE_SUPERSEDED,
                superseded_seq=supersedes_seq,
                carrier=mode,
            )

        # 第 4 步（#1191）：消息事件已落盘（= 审计留痕）之后，才把非会话级约束登记进
        # 独立规则层（与注入侧 `scoped_context_facts` 同源）。任一分支（launch / queue /
        # steer）成功后才走到这里 ⇒ 被拒请求零副作用（审查 finding C4）。
        if scoped_annotations:
            store = self._require_scoped_store()
            # 写成功后惰性补写元数据 project_key（写前那次是纯读；键在会话启动后不再
            # 变化，直接复用写前解析结果，不重复跑 git 解析）。登记用键与面板/注入同口径。
            await self._record_session_project_key(session_id, scoped_project_key)
            registered_at = datetime.now(UTC).isoformat(timespec="milliseconds")
            for annotation in scoped_annotations:
                store.register(
                    annotation["scope"],
                    project_key=(
                        scoped_project_key
                        if annotation["scope"] == ConstraintScope.PROJECT.value
                        else None
                    ),
                    fact_type=annotation["fact_type"],
                    value=annotation["value"],
                    registered_at=registered_at,
                )
        return result

    async def _assert_supersedable(self, session_id: str, superseded_seq: int) -> None:
        """校验 supersede 目标（ADR-0030 §4.4 第 1 步 / D8）。不合法 → 409。"""
        events = await anyio.to_thread.run_sync(
            self._store.read_events, session_id
        )
        target = next((e for e in events if e.seq == superseded_seq), None)
        if target is None or target.type != USER_MESSAGE:
            raise SupersedeTargetInvalid(
                f"seq {superseded_seq} 不是本会话的 user/message"
            )
        if target.data.get("injected_by"):
            raise SupersedeTargetInvalid(
                f"seq {superseded_seq} 是运行时注入的消息，用户不可编辑"
            )
        if any(
            e.type == MESSAGE_SUPERSEDED and e.data.get("superseded_seq") == superseded_seq
            for e in events
        ):
            # 已被取代：拒绝而不是幂等放行。放行意味着还要再投递一次 B——
            # 那会在排队场景里堆出两条同样的待发送消息，比一个 409 糟得多。
            # 投影侧的幂等（同一 seq 被取代两次以最早一条为准）在 derive_messages
            # 里独立成立，与这里的写侧校验不矛盾（ADR-0030 §4.2.3）。
            raise SupersedeTargetInvalid(f"seq {superseded_seq} 已被取代过")
        # D8：与前端 latestEditableTurn 同一判据——「最新**可编辑**用户消息」
        # 排除 runtime 注入（injected_by）：failure-guard 纠正消息排在最后时，
        # 若把它算进 latest，用户真实末条将永远 409，而前端却给出编辑按钮
        # （两端必有一端在说谎）。注入消息本身不可被取代（上面已拒）。
        latest_user_seq = max(
            (
                e.seq
                for e in events
                if e.type == USER_MESSAGE and not e.data.get("injected_by")
            ),
            default=None,
        )
        if latest_user_seq != superseded_seq:
            raise SupersedeTargetInvalid(
                f"seq {superseded_seq} 不是最新一条用户消息（最新为 {latest_user_seq}）"
            )

    async def cancel_queue(self, *, session_id: str, queue_id: str) -> bool:
        """取消尚未消费的排队消息（PRD §5.3）。

        幂等失败语义：queue_id 已取消 / 已消费 / 不存在 →
        ``QueueItemNotFound``（前端 404）；取消成功 → 写一条
        ``QUEUE_CANCELLED`` SessionEvent，返回 True。

        判据**不只看内存镜像**（D5：事件流是唯一事实）：镜像只是缓存，重启后
        "编辑排队项"请求照常合法——按事件流上的未投递集合校验（同
        `list_undelivered_inputs` 的口径），命中即取消（镜像里没有就只写事件，
        缓存由重建/摘除语义对齐）。
        """
        self._validate_session_id(session_id)
        if not await self.has_session(session_id):
            raise SessionNotFound(f"session '{session_id}' not found")
        cancelled = await self._message_queues.cancel(
            session_id=session_id, queue_id=queue_id
        )
        if not cancelled:
            # 镜像未命中：按事件流复核（重启后镜像为空 / 该项从未进过本进程缓存）。
            # 只有事件流判定"确实不存在/已取消/已消费"才 404。
            pending = await self.list_undelivered_inputs(session_id)
            if not any(p.kind == KIND_QUEUE and p.input_id == queue_id for p in pending):
                raise QueueItemNotFound(
                    f"queue item '{queue_id}' not found, already consumed, or cancelled"
                )
        self._append_session_event(session_id, QUEUE_CANCELLED, queue_id=queue_id)
        return True

    # ── 未投递输入：投递驱动（ADR-0030 D4 / D7 / §4.7）────────────────

    async def list_undelivered_inputs(self, session_id: str) -> list[UndeliveredInput]:
        """本会话尚未变成 run 的输入，按到达顺序（seq）——`GET /queue` 与投递共用。

        判据全在事件流上（``derive.undelivered_inputs``），**不读内存队列**：
        只有事件流同时看得见 queue 与 steer 的到达顺序，也只有它跨崩溃存活
        （D5）。内存那份 `MessageQueueManager` 是缓存，不是事实来源。
        """
        self._validate_session_id(session_id)
        if not await self.has_session(session_id):
            raise SessionNotFound(f"session '{session_id}' not found")
        events = await anyio.to_thread.run_sync(
            self._store.read_events, session_id
        )
        return undelivered_inputs(events)

    async def _record_goal_round_started(self, session_id: str) -> None:
        """AC8：一条 goal 轮次真正进入模型历史后，`rounds_started` 才 +1。

        调用点固定在 ``deliver_next_undelivered`` 拿到 run_id 之后——run/started
        必然在 user/message 之后落盘，所以这个时点等价于 dsh 的
        "entered step 的 user/message 才消耗轮次"。记账失败只记日志：投递已经
        发生，不能因为一条账目事件回滚整个续跑。
        """
        try:
            existing = await anyio.to_thread.run_sync(
                self._store.read_events, session_id
            )
            outcome = await self._apply_write_with_conflict_retry(
                session_id,
                existing,
                lambda session: append_goal_change(session, "round_started"),
            )
            if not outcome.ok:
                logger.warning(
                    "goal 轮次记账被拒（session=%s）：%s", session_id, outcome.reason,
                )
        except Exception:
            logger.exception("goal 轮次记账失败（session=%s）", session_id)

    async def deliver_next_undelivered(
        self,
        *,
        session_id: str,
        amend: AmendOptions | None = None,
    ) -> LaunchResult | None:
        """取 1 条未投递输入接力开新 run（ADR-0030 §4.5.5）。None = 无待投递。

        **一次只投递一条**：投递会开新 run，后续输入在下一个终态继续接力——
        否则一次终态会并行开出 N 个 run。

        消费事实在**投递成功之后**才写（``queue/consumed`` / ``steer/applied``）：
        崩溃窗口的两种坏结果不对称——"已消费但没投递"= 消息永久静默丢失
        （用户看不见、无从恢复），"已投递但没记消费"= 重启后再投一次
        （重复回答，用户看得见）。选后者（同 §4.4 的取舍方向）。

        local fuse（#308）：本路径**没有**请求级覆盖（排队项按契约不携带 budget，
        `11 §6.1`），生效值 = Deployment 默认（500）——由 ``resume_and_launch`` 解析。

        `ActiveRunConflict` 直接上抛：调用方（HTTP flush）翻 409；终态驱动侧
        自己吞掉并记日志——此时输入仍在事件流里，下一个终态会再试（不会丢）。
        """
        pending = await self.list_undelivered_inputs(session_id)
        if not pending:
            return None
        nxt = pending[0]
        user_input_metadata: dict[str, Any] = {
            key: value
            for key, value in (
                ("revoke_fact_id", nxt.revoke_fact_id),
                ("refutes_event_id", nxt.refutes_event_id),
            )
            if value is not None
        }
        if nxt.protected_facts:
            user_input_metadata["protected_facts"] = nxt.protected_facts
        if nxt.attachments:
            # #823 / MM-02：排队/steer 项投递成新 run 时，附件引用随之进入 user/message。
            user_input_metadata["attachments"] = nxt.attachments
        if nxt.origin is not None:
            # #1359 阶段 3：来源随 user/message 落盘（goal = 自动续跑轮次）。
            user_input_metadata["origin"] = nxt.origin
        events = await anyio.to_thread.run_sync(
            self._store.read_events, session_id
        )
        if nxt.origin == GOAL_ORIGIN and nxt.kind == KIND_QUEUE:
            # P2-6：goal 轮次在 `message/queued` 与投递之间存在窗口。这期间用户
            # `/goal pause|complete|clear`（或撞审批 / 无进展 park）后，终态驱动
            # 仍会把它送出去跑一轮——AC2「pause 后不再续跑」在这个窗口不成立。
            # 判据放在**唯一投递口**：所有来源都路由到这里，比在每个改相位的地方
            # 各写一份回收逻辑更小也更难漏。回收后重新选队首（普通输入照常投递）。
            #
            # 只复核相位不够：`edit`（以及 `clear` + `create`）不改 active 相位却在
            # 窗口里换了目标，旧提示词会带着**上一版 objective** 跑一轮，之后
            # `round_started` 还记到新目标头上。入队时把渲染所依据的
            # `goal_id`/`revision` 写进排队项，投递前逐字比对，不一致即过期。
            goal_now = effective_goal(events)
            stale = (nxt.goal_id, nxt.revision) != (goal_now.goal_id, goal_now.revision)
            live = goal_now.defined and goal_now.phase is GoalPhase.ACTIVE
            if not live or stale:
                await self.cancel_queue(session_id=session_id, queue_id=nxt.input_id)
                if live:
                    # 目标还 active，只是版本变了：丢掉这条就再也没有 run 终态来
                    # 续跑（静默停摆）。按当前版本重新入队一轮，代价是那一轮的
                    # objective 已是新版——正是 edit 的语义。
                    await self._maybe_queue_goal_round(session_id)
                # 递归重选队首：普通输入排在后面时不该被 goal 轮次的回收连带跳过。
                # 每层都消费掉一条 goal 项，队列有限 ⇒ 必然收敛。
                return await self.deliver_next_undelivered(
                    session_id=session_id, amend=amend,
                )
        if _has_procedural_rule_signal(events, nxt.kind, nxt.input_id):
            user_input_metadata["remember_as_procedural_rule"] = True
        launched = await self.resume_and_launch(
            session_id=session_id, task=nxt.content, amend=amend,
            user_input_metadata=user_input_metadata or None,
        )
        # run_id 拿不到（超时）不阻塞投递：消费判据是 input_id，run_id 只是归因。
        run_id = await launched.run.wait_run_id()
        if nxt.origin == GOAL_ORIGIN and run_id is not None:
            # AC8：run/started 已落盘 ⇒ 本轮的 user/message 必已在模型历史里。
            # 只有这条路径写 round_started（排队未投递 / 投递失败都不消耗轮次）。
            await self._record_goal_round_started(session_id)
        if nxt.kind == KIND_QUEUE:
            await self._message_queues.take_queue_item(
                session_id=session_id, queue_id=nxt.input_id,
            )
            self._append_session_event(
                session_id, QUEUE_CONSUMED, queue_id=nxt.input_id, run_id=run_id,
            )
        else:
            await self._message_queues.take_steer(
                session_id=session_id, steer_id=nxt.input_id,
            )
            self._append_session_event(
                session_id, STEER_APPLIED,
                steer_id=nxt.input_id, applied_seq=None, run_id=run_id,
            )
        return launched

    async def _maybe_queue_goal_round(self, session_id: str) -> None:
        """run 终态后决定是否自动续跑一轮目标（#1359 阶段 3 / AC7–AC10）。

        准入是四个**独立**条件的合取（任一不成立就静默不续跑）：

        1. 目标投影 ``phase == active``；
        2. session 在本进程的 activation 集合里（``/goal create|resume`` 武装）；
        3. ``rounds_started < max_goal_rounds``；
        4. 进程配置 ``goal_auto_round_enabled``（默认关；activation 只在本进程内存里，
           重启后必须仍默认关，否则落盘的目标会在重启后自行续跑）。

        决策 b（撞审批点就 park）：非 ``danger-full-access`` 档下自动续跑会在
        审批闸门停下（根 registry 恒有 ``bash``：DANGER + MUTATING，其他档位
        也得逐次审批写类工具）——此时**不入队**，而是把目标置 ``blocked`` +
        ``blocked_reason={code: "approval-required"}``。人处理审批 / 改档后
        ``/goal resume``，该次显式 resume 授予**一轮**续跑额度，下一轮正常入队；
        跑完再终态时若仍是非 danger 档就重新 park
        （``_goal_resume_round_allowance``）。否则自动续跑会停在审批卡上，形成
        "目标 active 却无人推进"的静默卡死。

        另外两条是语义护栏，不是新条件：已有未投递的 goal 轮次时不重复入队；
        刚结束的若是 goal 轮次且最近两轮无进展（digest 相同或为空），把目标置
        ``paused`` 并附 ``pause_reason``（AC9），不再入队。
        """
        events = await anyio.to_thread.run_sync(self._store.read_events, session_id)
        if not events:
            return
        if not self._settings.goal_auto_round_enabled:  # 上线开关（票面发布说明）
            return
        state = effective_goal(events)
        if not state.defined or state.phase is not GoalPhase.ACTIVE:
            return
        if session_id not in self._goal_armed:
            return
        if state.rounds_started >= state.max_goal_rounds:
            return
        pending = undelivered_inputs(events)
        if any(item.origin == GOAL_ORIGIN for item in pending):
            return  # 已有一条在队列里，避免终态重复入队
        if _last_user_message_is_goal_round(events) and goal_rounds_stalled(events):
            await self._pause_goal_for_no_progress(session_id, events, state)
            return
        mode = _effective_permission_mode(events)
        if mode is not PermissionPolicy.DANGER_FULL_ACCESS:
            if session_id not in self._goal_resume_round_allowance:
                await self._block_goal_for_approval(session_id, events, state, mode)
                return
            self._goal_resume_round_allowance.discard(session_id)
        prompt = render_goal_round_prompt(state, state.rounds_started + 1)
        await self._queue_incoming_message(
            session_id=session_id,
            content=prompt,
            revoke_fact_id=None,
            refutes_event_id=None,
            protected_facts=None,
            remember_as_procedural_rule=False,
            # `goal_id`/`revision` = 本条提示词渲染所依据的目标版本；投递口据此
            # 判定排队期间目标是否已被 edit / clear+create 换掉（过期轮次回收）。
            user_input_metadata={
                "origin": GOAL_ORIGIN,
                "goal_id": state.goal_id,
                "revision": state.revision,
            },
        )

    async def _block_goal_for_approval(
        self,
        session_id: str,
        events: list[SessionEvent],
        state: GoalState,
        mode: PermissionPolicy | None,
    ) -> None:
        """决策 b（#1359 阶段 3）：非 danger 档下撞审批点 → ``blocked`` 而不是入队。

        判据是权限档：根 registry 恒注册 ``bash``（DANGER + MUTATING），
        ``workspace-write`` 下它需审批、``read-only`` 下写类 MUTATING 工具也需
        审批——非 ``danger-full-access`` 档的下一轮必然撞审批闸门。目标停在
        ``blocked`` 上语义诚实：不是"完成"，也不是"用户暂停"，人处理完审批
        （或改档）后 ``/goal resume`` 即恢复续跑。
        """
        outcome = await self._apply_write_with_conflict_retry(
            session_id,
            events,
            lambda session: append_goal_change(
                session,
                "block",
                blocked_reason={
                    "code": APPROVAL_REQUIRED_CODE,
                    "message": (
                        f"自动续跑会在审批点停下（当前权限档 "
                        f"{mode.value if mode is not None else '未声明'} 不是 "
                        "danger-full-access）；处理审批或修改权限档后 /goal resume"
                    ),
                },
                expected_revision=state.revision,
            ),
        )
        if outcome.ok:
            self._goal_armed.discard(session_id)
            logger.info("goal 撞审批点，已置 blocked（session=%s）", session_id)
        else:
            logger.warning(
                "goal 置 blocked 被拒（session=%s）：%s", session_id, outcome.reason,
            )

    async def _pause_goal_for_no_progress(
        self, session_id: str, events: list[SessionEvent], state: GoalState,
    ) -> None:
        """AC9：连续两轮无工具进展 → paused + 可读原因（不删目标，可 resume）。"""
        outcome = await self._apply_write_with_conflict_retry(
            session_id,
            events,
            lambda session: append_goal_change(
                session,
                "pause",
                pause_reason={
                    "code": NO_PROGRESS_CODE,
                    "message": (
                        "最近两轮没有产生新的工具活动（digest 相同或为空），"
                        "自动续跑已暂停；处理后可 /goal resume"
                    ),
                },
                expected_revision=state.revision,
            ),
        )
        if outcome.ok:
            self._goal_armed.discard(session_id)
            logger.info("goal 无进展，已暂停自动续跑（session=%s）", session_id)
        else:
            logger.warning(
                "goal 无进展暂停被拒（session=%s）：%s", session_id, outcome.reason,
            )

    async def on_run_terminal(self, session_id: str) -> None:
        """run 终态后的唯一驱动点（ADR-0030 D4 / §4.7）——接力投递下一条输入。

        幂等：无待投递输入、或已有别的入口拉起了在途 run 时都是 no-op。后者是
        竞态护栏：用户手动发消息（`/messages` 的 idle 分支）与终态驱动可能同时
        想开 run，先到者赢，另一方不重复开（输入留在事件流里等下一个终态）。

        由 `RunManager` 在 run 收口后调用（Web 层接线）；CLI 未接线时本方法
        不被调用，行为与接线前一致。
        """
        await self.refresh_progress_file(session_id)  # W-05：里程碑/失败结论边界
        async with _terminal_drive_lock(session_id):
            if self._run_manager.get_active(session_id) is not None:
                return  # 已有在途 run（用户手动开了）：不要双驱
            try:
                await self._maybe_queue_goal_round(session_id)
            except Exception:
                logger.exception(
                    "goal 自动续跑判定失败（session=%s），继续投递普通输入", session_id
                )
            try:
                await self.deliver_next_undelivered(session_id=session_id)
            except ActiveRunConflict:
                # 心跳式竞态：另一个入口在同一刻拉起 run。不丢事实——输入仍在事件流，
                # 下一个终态会再次尝试（这里刻意不 requeue：我们从没把它弹出内存镜像，
                # 投递决策读的是事件流，见 deliver_next_undelivered 的说明）。
                logger.info(
                    "终态驱动遇在途 run 竞态（session=%s）——输入留在事件流待下次接力",
                    session_id,
                )
            except SessionNotFound:
                logger.warning("终态驱动：session=%s 不存在，跳过接力", session_id)
            except WorkspaceNotFound as e:
                # #624-1：cwd 在 run 期间被外部删除（#615① 同形；P3 跟进批后由子型
                # SessionCwdUnavailable 携带，此处刻意捕父类——「未注册」形态到达时
                # 同款跳过语义也成立）。与 SessionNotFound 同款"留待下次"口径
                # （outbox：投递失败不丢消息）；不是 HTTP 调用方路径，
                # deliver_next_undelivered 的 409/404 翻译契约不受影响。
                logger.warning(
                    "终态驱动：session=%s 的 cwd 不可用，跳过接力：%s", session_id, e
                )

    # ── 取消 ─────────────────────────────────────────────────────────

    async def cancel(self, session_id: str) -> bool:
        """取消在途 run。返回 True 表示已取消，False 表示无在途 run（幂等）。

        session 不存在 → SessionNotFound。
        """
        if not await self.has_session(session_id):
            raise SessionNotFound(f"session '{session_id}' not found")
        return self._run_manager.cancel(session_id)

    # ── 归档（#171）──────────────────────────────────────────────────

    async def set_archived(
        self, session_id: str, *, archived: bool, entry_point: str
    ) -> bool:
        """归档 / 取消归档一个会话（#171）：只改列表可见性，不动任何事实。

        **只动 `session_meta.archived` 一列**——事件日志一字不改（spec 03 的 Full
        SessionEvent History 硬约束：系统不许偷删历史），项目账本一个字不动（归档与
        "在哪个项目"是两个正交轴），沙箱工件、checkpoint、operation ledger 也都不碰。
        归档可逆，所以入口层不需要二次确认（对比 ADR-0026 对硬删的要求）。

        三条守卫，顺序即契约（之后是两步写：懒补行 → 审计）：

        1. 422 `InvalidSessionId`：形态非法（路径穿越防线）必须最先，且先于 404
           —— 否则 `../x` 会先变成一个"不存在"。
        2. 404 `SessionNotFound`：与列表**同一条判据**（`read_session_summary` 读得出
           内容），所以"归档得掉"与"看得见"永远一致，不会给出一个列表里没有的 id 的
           假回执。
        3. 409 `ActiveRunConflict`（**只有归档方向**）：有在途 run 时拒绝。判据是
           `RunManager.get_active` 而**不是**硬删用的 `is_busy`——后者多出来的那一半覆盖
           "task 已 done / terminal 旗标未及置位"的 finalizer 窗口，那个窗口对"抽走地面"
           的删除是致命的（ADR-0029 D4），而归档不删任何东西、只写一行标记，故按票面用
           `get_active`。取消归档不成冲突：它只是把行放回列表，任何时候都安全。

        ①②③ 与 `delete_session` 的对应三步逐字同形（同一套判据、同一句文案来源），所以
        抽成 `_require_existing_session`（删除路径还要事件数，故它返回摘要对象）。

        ④ 懒补 `session_meta` 行：那些行只有 lineage 建树 / fork 写 provenance / run 存
        checkpoint 三处会补，普通会话可能根本没有行（AC3 明说"无行 = 未归档"），而
        `SessionMetaStore.set_archived` 对不存在的行**抛 `KeyError`**（那是 store 的
        contract 原文，且被 `tests/storage/test_sqlite_checkpoint_store.py` 钉住——所以
        不能把"自动建行"塞进 store，那是改一个所有调用方共用的契约）⇒ 没有行时先
        `upsert` 一行（`created_at` 与 lineage 建行同一口径）。不这么做，真机上"第一次
        归档一个从没 fork 过的会话"就是 500。
        ⑤ 审计。

        **已知的窄竞态**：④ 是"先读后写"，与并发的硬删交错时理论上会留下一条孤儿
        `session_meta` 行（日志已不在）。本票不加锁——`delete_session` 自身也是无锁的
        （见它的并发说明），且同一窗口在 lineage / checkpoint 两处懒补上本来就有；真要
        收敛得给 Store 加单语句 upsert，属另一票的范围。

        **幂等**：重复归档 / 重复取消都返回目标状态、不报错，且行数恒为 1（重跑只更新
        同一行）。审计每次被接受的请求写一条：被审计的事实是"用户动了这条会话"，不是
        "值变了"——重复归档同样值得留痕。
        """
        # ①②③ 存在性与在途 run（存在性那三步与删除共用，见 `_require_existing_session`）
        await self._require_existing_session(session_id)
        if archived and self._run_manager.get_active(session_id) is not None:
            raise ActiveRunConflict(
                f"session '{session_id}' has a run in flight; archive it after it finishes"
            )

        # ④ 懒补行 → 写标记
        meta = await self._session_meta_store.get(session_id)
        if meta is None:
            await self._session_meta_store.upsert(
                SessionMeta(
                    session_id=session_id,
                    created_at=_utc_now_iso(),
                    archived=archived,
                )
            )
        else:
            await self._session_meta_store.set_archived(session_id, archived)

        # ⑤ 审计：归档不是会话真相（不变量 #16/#22），痕迹只落结构化日志。只带 id 与
        #    动作——会话正文（标题 / 任务文本）是用户数据，进日志只是多余的泄露面
        #    （`memory/audit.py` 同款取舍）。
        log_event(
            logger,
            "session_archive",
            f"session archived={archived}: {session_id}",
            session_id=session_id,
            archived=archived,
            entry_point=entry_point,
        )
        return archived

    # ── 陈旧账行名清除（#616）─────────────────────────────────────────

    async def purge_stale_session_tool_limits(
        self,
        session_id: str,
        *,
        tool: str | None = None,
        entry_point: str,
        dry_run: bool = False,
    ) -> SessionToolLimitsPurge:
        """清掉 `session_budgets.tool_call_limits` 里**不在根 registry** 的陈旧名（#616）。

        #564 裁决 (a) 之后，坏名不再被新请求写入账行，但存量坏名（一次打错请求留下的）
        永久留存、每次 resume 重复告警。本方法是那条"存量陈旧账行的公开清除通道"：
        服务端用**根 registry** 权威判 stale（树级语义，客户端不掌握），只删 ceiling
        表里的陈旧键——**不动**消耗事实表 `tool_calls_by_tool` / `tool_attempts_by_tool`，
        也**不落** typed SessionEvent（预算变更本就不进会话真相；不变量 #16/#22）。

        根 registry 口径由注入的 `RegisteredToolNamesProvider` 按 Issue #1503 Q2 A
        提供；声明可用的根工具不得被判为 stale。

        守卫与语义：

        1. 形态 + 存在性复用 `_require_existing_session`：422 `InvalidSessionId` 先于
           404 `SessionNotFound`，与 `set_archived` / `delete_session` 同一套判据与文案
           （清除**不是**在途 run 冲突，故无 409）。
        2. 端口 `registered_tool_names` 未注入 ⇒ `RuntimeError` **fail-closed**：绝不
           拿空名字集去算（那会把**全部** ceiling 误判为陈旧并清空）。
        3. `tool` 未指定 ⇒ 整会话重整（清全部 stale 键）；`tool` 指定 ⇒ 仅当它落在
           stale 集才清它，点名**正常注册名 / 从未存在名**都是零改动 no-op。
        4. 判定在服务层（掌握根 registry），落盘在存储层单事务
           （`purge_session_tool_limits`：删键 + `tool_limits_purged` 审计 + version+1）。
           无 stale 键 ⇒ 直接返回空结果，不触碰账行、不碰审计、不 bump version。
        5. 审计痕迹：与 `set_archived` ⑤ 同款取舍——只落结构化日志（不是会话真相），
           只带 id / 动作 / 被清名，不带会话正文（已清名 → ceiling 的 durable 记录在
           `session_budget_events`）。
        6. `dry_run=True`（CLI 整会话重整的确认面）⇒ 照常算 stale 候选并返回
           **将清**的 `purged`（名 → 原 ceiling）与清后的 `remaining`，但 `rows=0`、
           `version` 为当前版本，**零写入**（不调存储写、不 INSERT 事件、不 bump）。
           供 CLI 打印"将清名单"后决定是否真执行。
        """
        await self._require_existing_session(session_id)
        budget_key, table, stale, version = await self._stale_tool_limit_candidates(
            session_id, tool=tool
        )
        if not stale:
            return SessionToolLimitsPurge(
                purged={}, remaining=table, rows=0, version=version,
            )
        if dry_run:
            return SessionToolLimitsPurge(
                purged={name: table[name] for name in stale},
                remaining={name: value for name, value in table.items() if name not in stale},
                rows=0,
                version=version,
            )
        result = await self._stores.delegation_tree_ledger.purge_session_tool_limits(
            budget_key, names=stale, source=entry_point,
        )
        log_event(
            logger,
            "system_log",
            f"session stale tool ceilings purged: {session_id}",
            component="session_budget",
            outcome="tool_limits_purged",
            session_id=session_id,
            entry_point=entry_point,
            purged=sorted(result.purged),
        )
        return result

    async def _stale_tool_limit_candidates(
        self, session_id: str, *, tool: str | None,
    ) -> tuple[str, dict[str, int], set[str], int]:
        """算出 `(budget_key, ceiling 表, 陈旧候选名, 当前 version)`（#616）。

        `purge_stale_session_tool_limits` 的真执行与 `dry_run` 共用本 helper——
        判据（谁陈旧）只写一遍，免得两条路径各算一套迟早漂移。

        fail-closed：端口 `registered_tool_names` 未注入 ⇒ `RuntimeError`，绝不拿
        空名字集把**全部** ceiling 误判为陈旧。`tool` 未指定 ⇒ 整会话（清全部 stale
        键）；`tool` 指定 ⇒ 仅当它落在 stale 集才收窄为它，点名正常/未知名 → 空集
        （调用方据此走零改动 no-op）。
        """
        if self._registered_tool_names is None:
            raise RuntimeError(
                "registered_tool_names 端口未注入（组合根未适配）：拒绝以空名字集"
                "清理——否则会把全部 ceiling 误判为陈旧并清空（fail-closed）"
            )
        registered = await self._registered_tool_names(session_id)
        events = await anyio.to_thread.run_sync(self._store.read_events, session_id)
        budget_key = session_budget_key(events, session_id=session_id)
        snapshot = await self._stores.delegation_tree_ledger.get_session_budget(
            budget_key
        )
        table: dict[str, int] = (
            dict(snapshot.limits.tool_call_limits) if snapshot is not None else {}
        )
        stale = {name for name in table if name not in registered}
        if tool is not None:
            stale = {tool} if tool in stale else set()
        version = snapshot.version if snapshot is not None else 0
        return budget_key, table, stale, version

    # ── 手动上下文压缩（#635）─────────────────────────────────────────

    async def compact_session_context(
        self,
        session_id: str,
        *,
        model: str | None = None,
        entry_point: str,
        dry_run: bool = False,
    ) -> SessionContextCompaction:
        """手动触发一次上下文压缩（CLI / Web 共用的**唯一实现**，#635）。

        顺序即契约（每步拒绝都早于产生可观察副作用）：

        1. `_require_existing_session`：422 `InvalidSessionId` 先于 404
           `SessionNotFound`（与 `set_archived` / `delete_session` 同一套判据）。
        2. 解析摘要模型——**在任何副作用之前**完成（fuse 纪律）：优先级为显式
           `model` > `settings.summary_model` > 主模型（None）。非法模型名经
           `ModelConfig.resolve_selection` 抛 `ConfigError`（Web 映射 422 / CLI exit 1）。
        3. `RunManager.is_busy` → `ActiveRunConflict`（Web 409 / CLI exit 1），**零写入**。
        4. per-session in-flight 防重 guard（`_compact_in_flight`，`finally` 释放）：
           防 Web 连点 / CLI 并发穿过 `is_busy`（压缩不是 run，`is_busy` 看不见它）。
        5. `session_lock` **只覆盖"判忙 + 快照"短决策点**（`runmanager.py:320-329`
           明令不得持锁跨长耗时操作：持锁 10–60s 会阻塞 `resume_and_launch` 的 CAS
           临界区、暂停恢复两阶段与 run 终结接力）；LLM 调用期间锁已释放；落盘前由
           `write_guard` 重拿锁并复验（事件数未被并发改动 / 仍不 busy）再写 bracket。
        6. 调 `ContextBuilder.compact_now(session)`（T2 产物）走**真实管线**。若
           `compacted_turn_count == 0`（无可压缩早期轮 / 校验闸门失败）→ **零写入**
           返回"水位过低"。失败记录已由 compact_now 落 `context/compaction_failed`，
           会话可继续（无坏摘要）。
        7. `dry_run=True` → 只算当前水位并返回"将压缩"，**零 LLM 调用、零写入**。

        为什么手动压缩用 `is_busy` 而不是 `get_active`（实质论证）：手动压缩要**写
        会话事件日志**（bracket 三事件），与归档（只写正交的 `session_meta` 列、完全
        不碰事件日志）不同，而与硬删同属"别人可能还在写日志"的资源。更具体地，run 的
        finalizer 窗口存在 seq 竞态（#560-B）：`run.finish()` 置终态后，`_drive` 的
        finally 仍可能经 `_notify_run_terminal` → `deliver_next_undelivered` →
        `resume_and_launch` 追加事件并起新 run；压缩若在该窗口按自己读到的聚合追加
        bracket，会撞上"两个聚合各自推算 seq"的竞态。`is_busy` 恰把这一收尾窗口视为忙
        （见其 docstring），`get_active` 不视为忙。

        `entry_point` 区分 CLI / API（审计日志用）。
        """
        # ① 形态 + 存在性
        await self._require_existing_session(session_id)

        # ② 摘要模型解析（零副作用前；非法名 → ConfigError）
        summary_model = await self._resolve_compaction_summary_model(model)

        # ③ 在途 run：响亮拒绝、零写入
        if self._run_manager.is_busy(session_id):
            raise ActiveRunConflict(
                f"session '{session_id}' has a run in flight; "
                "compact it after the run finishes"
            )

        # ④ per-session in-flight 防重
        if session_id in self._compact_in_flight:
            raise CompactionInProgress(
                f"session '{session_id}' already has a compaction in progress"
            )
        self._compact_in_flight[session_id] = True
        try:
            # ⑤ 短持锁：判忙复验 + 事件快照（LLM 期间不持有）
            lock = self._run_manager.session_lock(session_id)
            async with lock:
                if self._run_manager.is_busy(session_id):
                    raise ActiveRunConflict(
                        f"session '{session_id}' has a run in flight; "
                        "compact it after the run finishes"
                    )
                events = await anyio.to_thread.run_sync(
                    self._store.read_events, session_id
                )
                snapshot_event_count = len(events)

            session = Session(session_id, self._store, list(events))
            from agent_harness.context.tokens import estimate_message_tokens
            from agent_harness.session.derive import derive_messages

            # #823 / MM-02（A6）：`tokens_before` 必须与 `compact_now` 的视觉口径
            # 一致——带图会话 + 视觉模型下用 vision=False 投影（占位符文本）估算
            # 会与实际投影（图片块）漂移。按会话**当前请求模型**判定。
            tokens_before = estimate_message_tokens(
                derive_messages(
                    session.events,
                    supports_vision=self._session_model_supports_vision(session),
                )
            )
            effective_summary_name = (
                model if model is not None else self._settings.summary_model
            )

            # ⑦ dry_run：只算水位，零 LLM、零写入
            if dry_run:
                will_compact = self._has_compactable_early_turn(session)
                return SessionContextCompaction(
                    bracket_id=None,
                    source_seq_start=None,
                    source_seq_end=None,
                    tokens_before=tokens_before,
                    tokens_after=tokens_before,
                    compacted_turn_count=1 if will_compact else 0,
                    summary_model=effective_summary_name or None,
                    dry_run=True,
                )

            # ⑥' #1197 项 3：无可压缩早期轮 ⇒ **类型化拒绝**（409
            # `{reason: "no_early_turns"}`），不再吞成 200 + `compacted_turn_count=0`
            # 的"水位过低"。判据与 compactor 的 `early` 窗口**同源**
            # （`compactable_early_window`，经 `_has_compactable_early_turn`），
            # 且判定在任何 LLM 装配 / 任何写入之前——被拒路径**零写入**。
            #
            # 放在 dry_run 之后：dry_run 是**预览**（自己的 DTO 契约，"将压缩 / 不
            # 会压缩"），不是用户的压缩动作，不适用"被拒"语义。
            if not self._has_compactable_early_turn(session):
                raise NoCompactableEarlyTurn(
                    f"session '{session_id}' has no compactable early turn; "
                    "there is nothing to summarize yet"
                )

            # ⑥ 真实管线；写 bracket 前由 write_guard 重拿锁 + 复验
            from agent_harness.context.compactor import (
                CompactionPostWriteError,
                ContextWindowExceededError,
            )

            builder = await self._compact_context_builder(session, summary_model)
            write_guard = self._compaction_write_guard(
                session_id, lock=lock, snapshot_event_count=snapshot_event_count,
            )
            try:
                result = await builder.compact_now(session, write_guard=write_guard)
            except CompactionPostWriteError:
                # bracket 三事件**已落盘**后的复核失败（重投影不一致 / 仍越硬护栏）：
                # 历史已变，绝不能吞成 below-floor DTO 谎报"未改动"（F2 #635）。响亮
                # 失败：Web 映射 500、CLI exit 1，由调用方给出可操作的文案。
                raise
            except ContextWindowExceededError:
                # **写前**校验闸门失败：compact_now 已把失败记录落
                # `context/compaction_failed`；无坏摘要、无 bracket，会话可继续
                # （与自动路径"低估值安全继续"同一结果面）。
                result = None
            if result is None or not result.compacted_turn_count:
                log_event(
                    logger,
                    "system_log",
                    f"session context compact below floor: {session_id}",
                    component="session_context_compact",
                    session_id=session_id,
                    entry_point=entry_point,
                    outcome="below_floor",
                )
                return SessionContextCompaction(
                    bracket_id=None,
                    source_seq_start=None,
                    source_seq_end=None,
                    tokens_before=tokens_before,
                    tokens_after=tokens_before,
                    compacted_turn_count=0,
                    summary_model=effective_summary_name or None,
                    dry_run=False,
                )
            log_event(
                logger,
                "system_log",
                f"session context compacted: {session_id}",
                component="session_context_compact",
                session_id=session_id,
                entry_point=entry_point,
                outcome="compacted",
                bracket_id=result.bracket_id,
                compacted_turn_count=result.compacted_turn_count,
            )
            return SessionContextCompaction(
                bracket_id=result.bracket_id,
                source_seq_start=result.source_seq_start,
                source_seq_end=result.source_seq_end,
                tokens_before=tokens_before,
                tokens_after=result.token_estimate,
                compacted_turn_count=result.compacted_turn_count,
                summary_model=result.summary_model_id or (effective_summary_name or None),
                dry_run=False,
            )
        finally:
            self._compact_in_flight.pop(session_id, None)

    async def _resolve_compaction_summary_model(
        self, model: str | None,
    ) -> BaseChatModel | None:
        """解析摘要模型 client（#635）。优先级：显式 `model` > `settings.summary_model`
        > 主模型（None）。非法模型名经统一解析点 `ModelConfig.resolve_selection` 抛
        `ConfigError`；本方法无副作用（不读写会话）。"""
        name = model if model is not None else self._settings.summary_model
        if name is None or not name.strip():
            return None
        # F10 (#635)：判空用 strip，传给统一解析点也用 **strip 后**的值——否则
        # 带空白的显式名（`--model " x "`）会以原文去 catalog 查名而误报未知模型；
        # 与自动路径（assembly.py:522）的 strip 口径一致。
        name = name.strip()
        from agent_harness.model.config import ModelConfig
        from agent_harness.model.provider import create_chat_model
        from agent_harness.model.provider_store import ProviderStore

        store = ProviderStore.for_settings(self._settings)
        config = ModelConfig.resolve_selection(self._settings, name, store)
        return create_chat_model(config)

    def _session_model_config(self, session: Session) -> ModelConfig:
        """`Session` 形态的**薄封装**：取 `session.events` 后委托给
        `_session_model_config_from_events`（解析口径与 warning 都在那里，单点）。
        保留本方法只是给三条持有 `Session` 的旧调用点（`_compact_context_builder` /
        `_session_model_supports_vision`）一个便利入口。
        """
        return self._session_model_config_from_events(session.events)

    def _session_model_config_from_events(
        self, events: list[SessionEvent]
    ) -> ModelConfig:
        """会话**当前生效**的模型配置（catalog / 自定义选择优先，回落默认链）。

        F3 (#635) 的解析口径单点：`_compact_context_builder`、`_session_model_supports_vision`
        （#823 A6 视觉口径）与 `_supports_vision_for_request`（#824 MM-03 发送端点门禁）
        共用，避免多处漂移。会话切换（catalog 未命中）记 warning 并回落默认链。
        吃 `events` 而非 `Session`：发送端点此刻只有事件快照、尚未构造 `Session` 聚合。
        """
        from agent_harness.model.config import ModelConfig, find_catalog_entry
        from agent_harness.model.provider_store import ProviderStore
        from agent_harness.session.model_switch import current_model_selection

        config = ModelConfig.from_settings(self._settings)
        provider, model_id = current_model_selection(events)
        if model_id is None:
            return config
        if find_catalog_entry(self._settings, provider or "", model_id) is None:
            logger.warning(
                "会话当前模型 %s/%s 已不在 catalog，回落默认链",
                provider, model_id,
            )
            return config
        return ModelConfig.resolve_selection(
            self._settings, model_id, ProviderStore.for_settings(self._settings),
        )

    def _supports_vision_for_request(
        self, events: list[SessionEvent], model_name: str | None
    ) -> bool:
        """本次带图请求将由其投影的模型是否支持视觉（#824 / MM-03，AC4 门禁口径）。

        `model_name` 为**显式 amend.model**（本请求一次性覆盖，`resume_and_launch`
        会把它持久化成会话模型）时为非 None，优先按它判定；否则按会话当前模型。

        **失败关闭**：模型解析抛任何异常（未知模型名 / 配置错误 / 测试替身无 key）
        一律按"未知能力不猜"回落 False ⇒ 门禁拒绝发图（不放行、不中断）。这与
        `_session_model_supports_vision` 同一纪律；显式未知 `amend.model` 在 web 层
        另有 `_validate_amend_for_existing_session` 的 422 前置。刻意吞异常，故
        docstring 不声称"不吞真实错误"。
        """
        from agent_harness.model.config import ModelConfig, model_supports_vision
        from agent_harness.model.provider_store import ProviderStore

        try:
            config = (
                ModelConfig.resolve_selection(
                    self._settings, model_name,
                    ProviderStore.for_settings(self._settings),
                )
                if model_name
                else self._session_model_config_from_events(events)
            )
        except Exception:  # noqa: BLE001 —— 能力面未知 ⇒ False（失败关闭），门禁不中断
            return False
        return model_supports_vision(self._settings, config)

    def _session_model_supports_vision(self, session: Session) -> bool:
        """会话当前请求模型是否支持视觉（#823 / MM-02，A6 口径统一）。

        **尽力而为**：本判定只用于 `tokens_before` 这类读数口径。若模型配置此刻
        无法解析（如测试替身未配 key，或部署配置有误），按"未知能力不猜"的既有契约
        回落 False——真正的压缩会在 `_compact_context_builder` 里响亮失败，故这里
        不吞掉任何本该暴露的错误，只保证读数路径不因能力面缺席而中断。
        """
        from agent_harness.model.config import model_supports_vision

        try:
            config = self._session_model_config(session)
        except Exception:  # noqa: BLE001 —— 能力面未知 ⇒ False（不猜），读数不中断
            return False
        return model_supports_vision(self._settings, config)

    async def _compact_context_builder(
        self, session: Session, summary_model: BaseChatModel | None,
    ) -> ContextBuilder:
        """为手动压缩装配一个 `ContextBuilder`（#635）。

        **不**走 `build_runtime`（那会建 sandbox / tooling / capability，对一个非破坏性
        压缩动作是过大的副作用面）；本 builder 只承载压缩管线所需的模型 + 预算 + 摘要
        模型接缝。因此手动路径的 `reserved_tokens` 不含 system_prompt / 运行时快照
        （自动路径的 build 装配带它们）——压缩语义（同一 `ContextCompactor` + 同一
        bracket + 同一重投影确认）不受影响，只有 target 闸门的保留量略小。组合根若要
        注入完整装配的 builder，可覆盖本方法（T4/T5 接缝）。

        **F11 (#635) 诚实说明**：为取 `model_call_gate` 调用了 `self._get_wiring()`，
        这会触发 **capability 惰性装配**（不是零副作用的轻量读取）——所以本方法并非
        完全没有装配成本。之所以仍选此接缝：`model_call_gate` 是 #559 "摘要调用与主循环
        同闸"的必需项，而更轻的独立接缝需要给 `SessionService` 增 collaborator / 改
        ADR-0040 协作者契约（超本票范围）。改从更轻接缝取可作为后续票的优化。
        """
        from agent_harness.context.builder import ContextBuilder
        from agent_harness.model.config import model_supports_vision
        from agent_harness.model.provider import create_chat_model

        _, wiring = await self._get_wiring()
        # F3 (#635)：缺省摘要模型 = 主模型，必须跟随会话级模型覆盖（AC5："缺省 =
        # 主模型逐字节等价"）。自动路径经 `amend_with_session_model` →
        # `ModelConfig.resolve_selection` 解析会话模型；手动路径此前只看 settings，
        # 会话切换被忽略。解析口径单点在 `_session_model_config`（catalog 未命中记
        # warning 并回落默认链），保证两条路径对同一会话给出同一主模型。
        config = self._session_model_config(session)
        main_model = create_chat_model(config)
        return ContextBuilder(
            main_model,
            max_context_tokens=self._settings.max_context_tokens,
            auto_compact_threshold=self._settings.auto_compact_threshold,
            hard_guard_threshold=self._settings.hard_guard_threshold,
            summary_model=summary_model,
            model_call_gate=getattr(wiring, "model_call_gate", None),
            plan_reinject_every_messages=self._settings.plan_reinject_every_messages,
            keep_recent_tool_results=self._settings.keep_recent_tool_results,
            clear_at_least_tokens=self._settings.clear_at_least_tokens,
            model_supports_vision=model_supports_vision(self._settings, config),
            # #823 / MM-02（B2）：图片块 `detail` 档位（PRD D4/D11 可配置）。
            image_detail=self._settings.image_detail,
            # #823 / MM-02（B4）：发送前归一化目标（PRD D11 可配置）。
            image_normalize_max_dimension=self._settings.image_normalize_max_dimension,
            image_normalize_max_bytes=self._settings.image_normalize_max_bytes,
        )

    def _compaction_write_guard(
        self, session_id: str, *, lock: asyncio.Lock, snapshot_event_count: int,
    ) -> Callable[[int], AbstractAsyncContextManager[None]]:
        """落盘守卫**工厂**：重拿 `session_lock` + 复验（仍不 busy / 事件数未变）后写 bracket。

        LLM 调用期间锁已释放（见 `compact_session_context` ⑤）；本守卫只包住 bracket
        三事件的写入窗口——`runmanager.py:320-329` 禁止持锁跨长耗时操作。

        工厂化（F1 #635）：`compact_now` 在进 guard 前会落 `own_writes` 条失败记录，
        复验基线须为 `snapshot_event_count + own_writes`——把本次自身写入排除掉，否则
        "首试失败、重试成功"会被误判成并发改动。工厂入参由 `compact_now` 传入。
        """
        def factory(own_writes: int) -> AbstractAsyncContextManager[None]:
            @asynccontextmanager
            async def guard():
                async with lock:
                    if self._run_manager.is_busy(session_id):
                        raise CompactionConcurrentWrite(
                            f"session '{session_id}' has a run in flight; "
                            "compact it after the run finishes",
                            reason="run_busy",
                        )
                    current = await anyio.to_thread.run_sync(
                        self._store.read_events, session_id
                    )
                    if len(current) != snapshot_event_count + own_writes:
                        raise CompactionConcurrentWrite(
                            f"session '{session_id}' changed during compaction; retry",
                            reason="event_drift",
                        )
                    yield

            return guard()

        return factory

    @staticmethod
    def _has_compactable_early_turn(session: Session) -> bool:
        """dry_run 预览：是否存在可压缩的早期轮（与 compactor 闸门**一致**的判据）。

        前缀 / cut 规则与 `ContextCompactor.compact` **同源**：直接调
        `compactable_early_window`（G3 #635 抽取，判据只有一份），不再手抄副本；
        「非摘要 HumanMessage」计数同样走 compactor 的
        `non_summary_user_turn_count`（#1539——此前 import 私有的
        `_is_compaction_summary` 在本函数自拼判据，属跨包私有穿透）。

        判据与 `compact` 的 `compacted_turn_count` 计算式**完全一致**：early 窗口内
        非摘要 `HumanMessage` 数 > 0 才算可压（P2-1 #1197 修回——旧实现只判窗口
        非空，early 恰好只含上一轮压缩摘要 HumanMessage 时会误判为可压，真实管线
        以 0 计数走 below-floor 200 分支，绕过 409 `NoCompactableEarlyTurn`）。
        """
        from agent_harness.context.compactor import (
            compactable_early_window,
            non_summary_user_turn_count,
        )

        messages = session.derive_messages()
        prefix_end, cut = compactable_early_window(messages)
        return non_summary_user_turn_count(messages[prefix_end:cut]) > 0

    # ── 硬删（#172 / ADR-0029）────────────────────────────────────────

    async def delete_session(self, session_id: str) -> SessionDeletionStats:
        """Serialize hard deletion with resume/launch for the same session."""
        self._validate_session_id(session_id)
        async with self._run_manager.session_lock(session_id):
            return await self._delete_session_locked(session_id)

    async def _delete_session_locked(self, session_id: str) -> SessionDeletionStats:
        """用户显式硬删会话：事件日志 + 辅助 DB 行 + harness 自造的沙箱工件。

        与项目**软删除**口径的对照：删会话就是删会话（ADR-0029 D1——无墓碑、无回收站、
        不可恢复），项目只是"用户想留着的目录"，所以两者语义不同是有意的。

        **五条守卫，顺序即契约**（D4；①② 与归档共用 `_require_existing_session`）：

        1. 422 `InvalidSessionId`：形态非法——路径穿越防线，必须最先（后面每条都要用
           `session_id` 拼路径），且必须比 404 先判（否则 `../x` 会先变成一个"不存在"）。
        2. 404 `SessionNotFound`：摘要读不出内容（与 `GET /api/sessions` 同一条判据），
           所以"删得掉"与"看得见"永远一致，不给出一个列表里没有的 id 的删除假回执。
        3. 409 `ActiveRunConflict`：在途 run——用 `RunManager.is_busy` 而不是 `get_active`。
           `get_active` 把"task 已 done / terminal 未及置位"的收尾窗口视为**非**在途
           （那是重连续传的正确判据），而那个窗口恰恰是 finalizer 还在写盘的瞬间：
           删除不许在别人还在写日志时抽走地面。
        4. 409 `ActiveRunConflict`：有挂起审批。审批队列由 run 的 done-callback 回收，
           那个回调可能滞后于 task 收尾（#172 要求这道与上一道**都要**——只靠 ③ 会在
           滞后窗口里把"还有人等着被批准"的会话判成可删）。
        5. 409 `SessionHasChildren`：有 **fork** 子会话（`session_meta`）。
           刻意不级联（用户没选中的子会话不能静默消失）、刻意不 orphan（子会话会带着
           悬空来源链接），由用户先处理子会话。**委派**子会话不在此列（D5）：它是内部
           构造，且边由父日志承载、只是被 lineage 索引进 `session_meta`（下面的补偿步
           读的就是那份索引）——若也拒绝，任何用过子 Agent 的会话将永远删不掉。

        **删除顺序**（ADR-0029 D3）：Docker 私有资源先清，失败时保留 session 事件和映射，
        让同一 DELETE 可重试；此步成功后再按 D3 先 DB 行、后文件，每步幂等。列表是
        **文件系统驱动**的（`list_session_ids` 扫 `<root>/<sid>/events.jsonl`），所以
        "DB 已删、文件还在"仍是可自愈的崩溃窗口；反过来（文件先删）会留下无法自愈的
        孤儿 `session_meta` 行（lineage 里的幽灵父节点）。

        其中 DB 段多一步**跨会话的补偿**（D5）：`clear_delegation_parent` 会把"父是被删
        会话的委派子行"的父链接清空——委派子会话不阻止删除，但也不许留下指着死父的悬空
        链接。它动的是**别人**的行，所以行数照实计数并写进审计日志
        （`repaired_delegation_links`），前端响应体里不带它（#172 锁定的形状只有 id /
        deleted / events / detached_from_projects）。

        **删除面是白名单**（D2）：只删 harness 用 `workspace_dir + session_id` 自己拼出的
        `sessions/<sid>/`、`workspaces/<sid>.json`、`workspaces/<sid>/`，**永不读**沙箱映射
        里的 `workspace_root`——ADR-0027 之后它可以是用户的真实仓库（回归锁：
        `test_cwd_session_delete_never_touches_the_user_directory`）。也因此不必怕
        `resume_and_launch` 把 cwd 会话的映射改写成默认目录（见 ADR-0029 D2 末段）：
        删除目标是由 id 算出来的，与映射此刻写着什么无关。

        **并发**：持有 `RunManager.session_lock` 到硬删完成，和恢复的 launch 临界区
        共用同一把锁。删除先完成时，排队的恢复会在锁内重读发现 session 已不存在；
        恢复先 launch 时，硬删仅在删除检查时仍有在途 run 才拒绝。并发的两次删除仍按原有幂等顺序
        串行执行，后一次在首步得到 404。
        """
        # ①② 形态 + 存在性（要删多少，在删之前就必须知道——删完就只能编了；
        #     这两步与归档共用 `_require_existing_session`）
        summary = await self._require_existing_session(session_id)
        store = self._store

        # ③ 在途 run
        if self._run_manager.is_busy(session_id):
            raise ActiveRunConflict(
                f"session '{session_id}' has a run in flight; cancel it first"
            )

        # ④ 挂起审批
        queue = self._approval_queues.get(session_id)
        if queue is not None and queue.pending_ids():
            raise ActiveRunConflict(
                f"session '{session_id}' has a pending approval; resolve it first"
            )

        # ⑤ fork 子会话（`origin != "delegation"`：NULL 也当 fork 处理——保守拒绝，
        #    宁可让用户先去处理子会话，也不留一个悬空父链接）
        metas = await self._session_meta_store.list_all()
        children = [
            m.session_id
            for m in metas
            if m.parent_session_id == session_id and m.origin != "delegation"
        ]
        if children:
            raise SessionHasChildren(
                f"session '{session_id}' is the fork parent of {len(children)} "
                f"session(s): delete the child session(s) first"
            )

        # Docker 容器与私有卷是该会话的外部资源。先清理并保留映射到后续工件步骤；
        # 任何 Docker 错误向上传播，DB、事件和映射都留着，供同一 DELETE 安全重试。
        await anyio.to_thread.run_sync(
            self._workspace_registry.cleanup_docker_workspace_resources,
            session_id,
        )

        # ⑥ DB 行（先）——四张含 session_id 的表各自清自己的行。跨 Store 级联由调用方
        #    编排，不让任一 Store 隐式拥有别人的写语义（`SessionMetaStore.cleanup` 的原话）。
        #    解除计数用 `detach_session` 的返回值：它修剪的是原始账本，是**实际发生**的
        #    动作；自己再扫一遍 `list()` 只会得到一个近似值，还多一次同步磁盘 I/O。
        detached = await self._workspace_index.detach_session(session_id)
        # 委派子行的父链接要一起清：委派子会话放行（D5），但不许留下指着死父的悬空链接
        # （`build_lineage_tree` 会渲染成 `(parent missing)`，而那条边永远无法自愈）。
        repaired_links = await self._session_meta_store.clear_delegation_parent(
            session_id
        )
        await self._session_meta_store.cleanup(session_id)
        await self._checkpoint_store.delete_for_session(session_id)
        await self._operation_ledger.delete_for_session(session_id)
        await self._transport_ledger.delete_for_session(session_id)

        # ⑦ 文件（后）——白名单三条路径；同步磁盘 I/O 一律离开事件循环。
        await anyio.to_thread.run_sync(store.delete_session, session_id)
        await anyio.to_thread.run_sync(
            self._workspace_registry.discard_session_artifacts, session_id
        )
        # 本地 artifact 目录（#192）：与 sandbox 工件同一条纪律——只删 harness 用
        # setting + session_id 自己拼出来的路径，**不读映射**（ADR-0029 D2）。配了对象
        # 存储时远端对象不在此列（那些 Provider 没有 delete，记录为已知边界）。
        await anyio.to_thread.run_sync(
            discard_local_artifacts, self._settings, session_id
        )

        # ⑧-0 审计快照（#1075）：删除瞬间的运行 / 审批状态，必须读在下面 `pop` 之前
        #      ——审批队列一旦弹出，再问就只剩一个等于 0 的假象（那个 0 是造的，不是
        #      实读的）。值来自 RunManager / 审批队列的内存真实状态：守卫 ③④ 正常会
        #      把在途 run / 挂起审批 409 掉，所以活下来的删除路径通常就是 none/0；
        #      但守卫若变、或 run 恰在守卫与收口之间起步，这行日志仍如实反映当时状态。
        run_snapshot = _run_status_snapshot(self._run_manager, session_id)
        approval_queue = self._approval_queues.get(session_id)
        pending_approvals = (
            len(approval_queue.pending_ids()) if approval_queue is not None else 0
        )

        # ⑧ 进程内残留——排队消息与审批队列都按 session_id 索引，会话没了它们永远等不到
        #    消费者，且会让同 id 重建的会话继承上一世的队列。
        await self._message_queues.cleanup(session_id)
        self._approval_queues.pop(session_id, None)

        # ⑨ 审计：领域数据里不留墓碑（D1/D7），"它存在过"只在结构化日志里可查。
        #    只带 id、计数与删除瞬间的运行状态快照（`run` / `pending_approvals`）——
        #    删除不可撤销，审计要能回答"谁在何时删了哪个会话，删的时候有没有活"，
        #    但不需要（也不该）带走会话内容。`repaired_delegation_links` 是这次删除
        #    **动过的别人的行**（委派子会话的父链接），属于"删除的副作用"里最该被看见的一项。
        log_event(
            logger,
            "session_delete",
            f"session hard-deleted: {session_id}"
            f" | run: {run_snapshot} | pending_approvals: {pending_approvals}",
            session_id=session_id,
            run_state=run_snapshot,
            pending_approvals=pending_approvals,
            events=summary.event_count,
            detached_from_projects=detached,
            repaired_delegation_links=repaired_links,
        )
        return SessionDeletionStats(
            session_id=session_id,
            events=summary.event_count,
            detached_from_projects=detached,
        )

    # ── 证据保留 / 清理（#368 W-24）──────────────────────────────────────
    #
    # 首版**不做**固定天数自动删除（ADR-0004 / ADR-0029 Non-Goals）：用户能看到占用，
    # 显式预览、显式确认后才清理。清理面是"自己拼得出的本地 artifact 路径"——不读
    # 沙箱映射、不碰 ``agent-progress/``、绝不碰工作目录源码（ADR-0029 D2 同款安全
    # 形状）。远端 S3/MinIO 对象不在本票范围（那些 Provider 没有 delete）。

    async def get_session_usage(self, session_id: str) -> dict:
        """会话占用的近似/精确大小（零副作用只读）。

        返回逐项字节数与可回收量；列结构参照 ``docker system df`` 的
        ``TYPE / TOTAL / ACTIVE / SIZE / RECLAIMABLE`` 思路——这里按**存储面**
        （事件日志 / artifact / 进度文件）拆列，``reclaimable_bytes`` 即
        "在预览确认后可释放"的部分。所有"不存在"的面如实记 0，不伪造。
        """
        # 形态 + 存在性（与 preview/execute 同一契约：非法 id → 422，
        # 不存在的会话 → 404，而不是 200 配一串 0 误导调用方）。
        await self._require_existing_session(session_id)
        reachable, candidates, _pending, _children_stamps, _stamp, _events = (
            await self._cleanup_state(session_id)
        )
        if self._run_manager.is_busy(session_id):
            # 与 preview 同口径：在途 run 时 preview 把全部候选判 ``active_task``，
            # 没有"可回收"可言——否则 usage 会报出一个 preview 根本给不出的数。
            reclaimable = 0
        else:
            reclaimable = sum(
                size
                for ref, size in candidates.items()
                if _blocking_reason(reachable.get(ref)) is None
            )
        events_bytes = await anyio.to_thread.run_sync(
            _file_size, self._session_events_path(session_id)
        )
        if self._settings.artifact_dir.strip():
            artifacts_bytes = await anyio.to_thread.run_sync(
                _dir_size, self._artifact_dir_for(session_id)
            )
        else:
            artifacts_bytes = 0
        progress_bytes = await anyio.to_thread.run_sync(
            self._progress_bytes, session_id
        )
        return {
            "events_bytes": events_bytes,
            "artifacts_bytes": artifacts_bytes,
            "progress_bytes": progress_bytes,
            "artifact_count": len(candidates),
            "reclaimable_bytes": reclaimable,
            "computed_at": _utc_now_iso(),
        }

    async def preview_artifact_cleanup(
        self,
        session_id: str,
        mode: str = "unreferenced",
        selected_refs: list[str] | None = None,
    ) -> dict:
        """清理预览：可达集 + blocked/affected 明细 + 快照 token（CAS）。

        只支持 ``mode="unreferenced"``。``blocked`` 的 reason 取
        ``active_task`` / ``unreconciled_operation`` / ``fork_child_reference`` /
        ``referenced`` / ``evidence``；``affected`` 是"预览确认后可清"的候选（其证据
        引用会被 ``evidence_invalidated`` 列出）。``snapshot_token`` 供 execute 复验——
        预览后引用集变化即失效（Kubernetes resourceVersion 乐观并发）；token 同时
        纳入本次要清理的 ref 集合（#368 P3-3），execute 侧用请求 refs 复算。

        ``selected_refs``（#368 P3-3 UX 方案 a）：前端勾选变化后重取预览时传入**当前
        勾选集合**——token 用 ``sorted(set(selected_refs) & affected_refs)`` 生成，与
        execute 侧复算口径一致，使"取消勾选 → 拿新 token 执行"不再 409；交集同时挡掉
        传入的非法 / blocked ref。``None``（默认）保持旧行为：按 affected 全集生成。
        ``affected`` / ``blocked`` / ``evidence_invalidated`` / ``reclaimable_bytes``
        列表内容与是否传 ``selected_refs`` 无关（前端已持有全集，重取只为新 token）。
        """
        if mode != "unreferenced":
            raise ValueError(f"unsupported cleanup mode: {mode!r}")
        await self._require_existing_session(session_id)
        reachable, candidates, pending, children_stamps, stamp, events = (
            await self._cleanup_state(session_id)
        )
        blocked: list[dict] = []
        affected: list[dict] = []
        if self._run_manager.is_busy(session_id):
            blocked.extend(
                {"artifact_ref": ref, "reason": "active_task"} for ref in candidates
            )
        else:
            for ref, size in candidates.items():
                info = reachable.get(ref)
                reason = _blocking_reason(info)
                if reason is not None:
                    blocked.append({"artifact_ref": ref, "reason": reason})
                else:
                    affected.append({
                        "artifact_ref": ref,
                        "size": size,
                        "referenced_by": list(info["referenced_by"]) if info else [],
                    })
        affected_refs = {item["artifact_ref"] for item in affected}
        # 方案 a：勾选子集 → token 绑「勾选 ∩ 可清理」；不传 → 旧行为（affected 全集）。
        token_refs = (
            sorted(affected_refs)
            if selected_refs is None
            else sorted(set(selected_refs) & affected_refs)
        )
        # P3-6：复用 _cleanup_state 已读到的 events，不再二次读盘。
        state = derive_evidence_state(events)
        evidence_invalidated = sorted({
            record.evidence_id
            for records in state.by_criterion.values()
            for record in records
            if record.artifact_ref in affected_refs
        })
        return {
            "snapshot_token": self._snapshot_token_from_state(
                reachable, candidates, pending, children_stamps, stamp, token_refs,
            ),
            "affected": affected,
            "evidence_invalidated": evidence_invalidated,
            "reclaimable_bytes": sum(item["size"] for item in affected),
            "blocked": blocked,
        }

    async def execute_artifact_cleanup(
        self, session_id: str, snapshot_token: str, artifact_refs: list[str]
    ) -> dict:
        """执行清理：token 复验 + 逐 ref 重验不可达后才删（诚实明细，不做总结断言）。

        守卫顺序照 ``delete_session``：形态+存在性 → 在途 run → 挂起审批（两者都
        是 409 ``ActiveRunConflict``）。fork 子会话**不拒绝**——它折进可达集保护
        （子会话引用的 ref 会被重验判成 ``not_deleted``）。返回 ``deleted`` /
        ``failed`` / ``not_deleted``（``not_deleted`` 带 reason），UI 据此显示
        "已删/未删"，**不**展示"已全部清理"。
        """
        await self._require_existing_session(session_id)
        if self._run_manager.is_busy(session_id):
            raise ActiveRunConflict(
                f"session '{session_id}' has a run in flight; clean up after it finishes"
            )
        queue = self._approval_queues.get(session_id)
        if queue is not None and queue.pending_ids():
            raise ActiveRunConflict(
                f"session '{session_id}' has a pending approval; resolve it first"
            )
        reachable, candidates, pending, children_stamps, stamp, events = (
            await self._cleanup_state(session_id)
        )
        # P3-3：token 绑定"将被清理的 ref 集合"。预览侧可用 selected_refs 绑定勾选
        # 子集（方案 a），这里用「请求 refs ∩ 当前可清理集」复算——勾选与预览 token
        # 不一致（少了或多出不可清理项）即 409。同时保留逐 ref 重验：不可清理项仍如实
        # 记 not_deleted（执行契约）。
        affected_refs = {
            ref
            for ref in candidates
            if _blocking_reason(reachable.get(ref)) is None
        }
        current = self._snapshot_token_from_state(
            reachable, candidates, pending, children_stamps, stamp,
            sorted(set(artifact_refs) & affected_refs),
        )
        if current != snapshot_token:
            raise SnapshotTokenMismatch(
                f"cleanup preview for session '{session_id}' is stale; preview again"
            )
        not_deleted: list[dict] = []
        to_delete: list[str] = []
        for ref in artifact_refs:
            reason = _blocking_reason(reachable.get(ref))
            if reason is not None:
                not_deleted.append({"artifact_ref": ref, "reason": reason})
            else:
                to_delete.append(ref)
        result = await anyio.to_thread.run_sync(
            delete_local_artifacts, self._settings, session_id, to_delete
        )
        deleted = list(result["deleted"])
        failed = list(result["failed"])
        not_deleted.extend(
            {"artifact_ref": ref, "reason": "not_found"} for ref in result["not_found"]
        )
        not_deleted.extend(
            {"artifact_ref": ref, "reason": "invalid"} for ref in result["invalid"]
        )
        if deleted:
            # 记录清理代际 = 本次执行时的会话最大 seq；此后同 id 重建会产生更大的
            # creation seq，投影据此判"重建过"（#368 P3-1）。
            generation = max((event.seq for event in events), default=-1)
            await self._record_cleaned_artifacts(session_id, deleted, generation)
        return {"deleted": deleted, "failed": failed, "not_deleted": not_deleted}

    # ── 保留：内部助手 ──────────────────────────────────────────────────

    async def _children_by_parent(self) -> dict[str, list[str]]:
        """fork 子会话（``origin != "delegation"``）按父 id 归组。

        可达集递归与快照 token 都消费它：fork 子会话引用父会话的 artifact 是硬引用
        （``fork_child_reference``）；**委派子会话不参与**（#368 P3-8 判定，结论：
        排除合理）。理由（逐条可核）：

        1. 语义不同（spec 10 §11）：fork 用父 Session 事件前缀 seed child——父的
           artifact 引用被**逐字物化**进 child 自己的 durable 历史，删父原件即断
           child 恢复链；delegation 是 ``spawn``，child 是 fresh context/session，
           不继承父事件，父恢复只 replay 父自己的事件。
        2. 物理隔离：artifact 按 session 命名空间落盘（``artifact_dir/<sid>/``）。
           委派 child 的工具输出溢出走的是**根命名空间**的 overflow handler，但
           ``save(child_session_id, ...)`` 会被 ``LocalArtifactStore`` 的命名空间
           校验拒收并 fail-open（``tooling/overflow.py``），所以 child 既不产根
           artifact，也拿不到读回工具（coding/research 的 ``tool_scope`` 不含
           ``read_artifact``，见 ``agent/profiles.py``）——无法引用父原件。
        3. 与既有生命周期一致：``delete_session`` 对委派子会话放行（D5，仅
           ``clear_delegation_parent`` 解链），已按"委派引用不保护父 artifact"处理；
           本处若纳入保护会与删除语义自相矛盾（父删得掉、却清不掉原件）。

        因此委派 child 的引用是跨会话的审计交叉链接，不是父 artifact 的活引用。
        """
        metas = await self._session_meta_store.list_all()
        children_by_parent: dict[str, list[str]] = {}
        for meta in metas:
            if meta.parent_session_id and meta.origin != "delegation":
                children_by_parent.setdefault(meta.parent_session_id, []).append(
                    meta.session_id
                )
        return children_by_parent

    async def _reachable_for_session(
        self,
        session_id: str,
        children_by_parent: dict[str, list[str]],
        events: list[SessionEvent] | None = None,
    ) -> dict[str, dict]:
        """递归算一个会话（含其 fork 子树）的可达 artifact 集：``{ref: {referenced_by, reasons}}``。

        每条引用按语义打 reason（#368 独立审查 P0-1）——**只有活引用阻断删除**：

        - ``birth_certificate``：artifact 自身的 creation 事件、以及产生它的那条
          tool/result（``tool_call_id`` 与归属一致：#1722 起读 creation 事件，
          事件缺失/为空才回落对象元数据）——"出生证明"，
          不阻断（只剩出生证明的 artifact 正是本票要清的对象）；
        - ``referenced``：其他引用该 artifact 的 tool/result——活引用，阻断；#1041
          起 `context/compaction_failed.artifact_ref`（摘要失败保存的 raw 恢复快照，
          无 creation 事件）同样归此类——删掉即失去审计原件，按活引用阻断；
        - ``evidence`` / ``evidence_stale``：证据引用的 freshness 未 stale / 已 stale
          ——前者是活引用（阻断），后者是"删掉会失去什么"的告知（不阻断）；
        - ``unreconciled_operation`` / ``fork_child_reference``：阻断。

        阻断判据在 ``_blocking_reason``；``referenced_by`` 保留全部标签（含出生证明），
        让预览如实告诉用户"删掉会失去什么"。key 按 session 隔离（artifact 物理上不
        跨会话共享），"共享 ref"在本项目里就是"会话内多引用者 + fork 父子引用"。

        ``events``：调用方已读到的本会话事件（#368 P3-6，``_cleanup_state`` 复用同一次
        读取）；不传则本函数自己读（递归子会话、测试直调等路径）。
        """
        if events is None:
            events = await anyio.to_thread.run_sync(
                self._store.read_events, session_id
            )
        result: dict[str, dict] = {}

        def _add(ref: str, tag: str, reason: str) -> None:
            entry = result.setdefault(ref, {"referenced_by": [], "reasons": set()})
            if tag not in entry["referenced_by"]:
                entry["referenced_by"].append(tag)
            entry["reasons"].add(reason)

        tool_result_refs = {
            ref
            for event in events
            if event.type == TOOL_RESULT
            for ref, _tag in _artifact_refs_in_event(event)
        }
        birth_tool_call_ids = await self._artifact_birth_tool_call_ids(
            session_id, tool_result_refs, events
        )
        fresh_evidence_ids = await self._fresh_evidence_ids(session_id, events)

        for event in events:
            data = event.data if isinstance(event.data, dict) else {}
            if event.type == TOOL_RESULT:
                event_tcid = data.get("tool_call_id")
                for ref, tag in _artifact_refs_in_event(event):
                    meta_tcid = birth_tool_call_ids.get(ref)
                    is_birth = bool(
                        isinstance(event_tcid, str)
                        and event_tcid
                        and isinstance(meta_tcid, str)
                        and meta_tcid
                        and event_tcid == meta_tcid
                    )
                    _add(ref, tag, "birth_certificate" if is_birth else "referenced")
                continue
            if event.type == EVIDENCE_RECORDED:
                reason = (
                    "evidence"
                    if data.get("evidence_id") in fresh_evidence_ids
                    else "evidence_stale"
                )
            elif event.type in (ARTIFACT_CREATED, ARTIFACT_EXTERNALIZED):
                reason = "birth_certificate"
            elif event.type == CONTEXT_COMPACTION_FAILED:
                # #1041（spec 06 §8）：摘要失败保存的 raw 恢复快照是 durable 审计引用
                # ——删掉即失去"事后对账/人工恢复"的原件，按活引用阻断清理。
                reason = "referenced"
            else:
                continue
            for ref, tag in _artifact_refs_in_event(event):
                _add(ref, tag, reason)
        operations = await self._operation_ledger.list_for_session(session_id)
        for operation in operations:
            if needs_reconcile(operation) and operation.artifact_ref:
                _add(
                    operation.artifact_ref,
                    f"operation:{operation.operation_id}（未决）",
                    "unreconciled_operation",
                )
        for child_id in children_by_parent.get(session_id, []):
            child_map = await self._reachable_for_session(child_id, children_by_parent)
            for ref, info in child_map.items():
                for tag in info["referenced_by"]:
                    _add(ref, f"fork_child:{child_id}:{tag}", "fork_child_reference")
                result[ref]["reasons"].update(info["reasons"])
        return result

    async def _artifact_birth_tool_call_ids(
        self, session_id: str, refs: set[str], events: list[SessionEvent]
    ) -> dict[str, str | None]:
        """ref → 出生证明 ``tool_call_id``（#1722 事件优先、元数据兜底）。

        归属的权威事实在 ``artifact/created`` / ``artifact/externalized`` 事件
        （GLOSSARY；``session/progress.py`` 同源投影）。事件里该 ref 的 ``tool_call_id``
        为非空字符串时以其为准；事件缺失或字段为空（``None`` / ``""`` / 缺键）→
        回落 ``store.load()`` 的对象元数据（Local 旁挂、S3 持久化；MinIO 恒 None）。
        两来源都无值 → None，调用方据此 fail-closed 判活引用（宁可误拦不可误删）。
        """
        event_tcids = _artifact_event_tool_call_ids(events)
        missing = {ref for ref in refs if ref not in event_tcids}
        meta_tcids = (
            await self._artifact_meta_tool_call_ids(session_id, missing)
            if missing
            else {}
        )
        return {ref: event_tcids.get(ref) or meta_tcids.get(ref) for ref in refs}

    async def _artifact_meta_tool_call_ids(
        self, session_id: str, refs: set[str]
    ) -> dict[str, str | None]:
        """ref → 对象元数据的 ``tool_call_id``（归属兜底来源；读不到 → None）。"""
        store = self._artifact_store_for(session_id)
        result: dict[str, str | None] = {}
        for ref in refs:
            if store is None:
                result[ref] = None
                continue
            try:
                artifact = await store.load(ref)
            except (KeyError, OSError):
                result[ref] = None
                continue
            result[ref] = artifact.tool_call_id
        return result

    async def _fresh_evidence_ids(
        self, session_id: str, events: list[SessionEvent]
    ) -> set[str]:
        """该会话 freshness 判定为 fresh 的 ``evidence_id`` 集合（fail-closed）。

        复用证据投影的求值机器（当前工作区 manifest + git HEAD + artifact
        可读回/归属/已清理，与 ``evidence_state`` 同源）。求不出 freshness 时
        ``evaluate_evidence_freshness`` 本身 fail-closed 判 stale ⇒ 该证据引用
        **不阻断**删除（#368 独立审查 P0-1：stale 证据是"删掉会失去什么"的告知，
        不是活引用）。
        """
        state = derive_evidence_state(events)
        if not state.by_criterion:
            return set()
        root = session_cwd(events)
        covered = sorted({
            item.path
            for records in state.by_criterion.values()
            for record in records
            for item in record.workspace_manifest.files
        })
        current_manifest = await self._current_evidence_manifest(root, covered)
        needs_head = any(
            record.base_head is not None
            for records in state.by_criterion.values()
            for record in records
        )
        current_head = await self._git_head(root) if needs_head else None
        store = self._artifact_store_for(session_id)
        needs_cleaned = any(
            record.artifact_ref
            for records in state.by_criterion.values()
            for record in records
        )
        cleaned: dict[str, int] = (
            await anyio.to_thread.run_sync(self._get_cleaned_artifacts, session_id)
            if needs_cleaned
            else {}
        )
        creation_seqs = _artifact_creation_seqs(events)
        event_tool_call_ids = _artifact_event_tool_call_ids(events)
        fresh: set[str] = set()
        for records in state.by_criterion.values():
            for record in records:
                readable: bool | None = None
                attribution_ok: bool | None = None
                artifact_cleaned = False
                if record.artifact_ref:
                    readable, attribution_ok, artifact_cleaned = (
                        await self._check_evidence_artifact(
                            store,
                            record,
                            session_id,
                            cleaned=cleaned,
                            creation_seqs=creation_seqs,
                            event_tool_call_ids=event_tool_call_ids,
                        )
                    )
                freshness = evaluate_evidence_freshness(
                    record,
                    current_manifest=current_manifest,
                    current_head=current_head,
                    artifact_readable=readable,
                    artifact_attribution_ok=attribution_ok,
                    artifact_cleaned=artifact_cleaned,
                )
                if freshness.status == "fresh":
                    fresh.add(record.evidence_id)
        return fresh

    async def _cleanup_state(
        self, session_id: str
    ) -> tuple[
        dict[str, dict],
        dict[str, int],
        list[str],
        dict[str, list[int] | None],
        list[int] | None,
        list[SessionEvent],
    ]:
        """一次性算齐预览/执行/token 所需的确定状态。

        返回 ``(reachable, candidates, pending, children_stamps, events_stamp, events)``：
        ``children_stamps`` 是直接 fork 子会话 id → 其 ``events.jsonl`` 的
        ``(size, mtime_ns)``——token 必须覆盖子会话引用变化（#368 独立审查 P1-1：
        子会话新增引用时父 events 不变，旧 token 不能漏）。``events`` 是本会话事件
        的同一次读取（#368 P3-6：preview 复用它算 evidence_invalidated，不再二次读盘）。
        """
        children_by_parent = await self._children_by_parent()
        events = await anyio.to_thread.run_sync(self._store.read_events, session_id)
        reachable = await self._reachable_for_session(
            session_id, children_by_parent, events=events
        )
        candidates = await anyio.to_thread.run_sync(
            self._list_local_artifacts, session_id
        )
        operations = await self._operation_ledger.list_for_session(session_id)
        pending = sorted(
            operation.operation_id
            for operation in operations
            if needs_reconcile(operation)
        )
        children = sorted(children_by_parent.get(session_id, []))
        children_stamps = {
            child_id: await anyio.to_thread.run_sync(
                _stat_stamp, self._session_events_path(child_id)
            )
            for child_id in children
        }
        stamp = await anyio.to_thread.run_sync(
            _stat_stamp, self._session_events_path(session_id)
        )
        return reachable, candidates, pending, children_stamps, stamp, events

    @staticmethod
    def _snapshot_token_from_state(
        reachable: dict[str, dict],
        candidates: dict[str, int],
        pending: list[str],
        children_stamps: dict[str, list[int] | None],
        stamp: list[int] | None,
        selected_refs: list[str],
    ) -> str:
        """可达集各 ref 的 reasons + 大小 + 未决 op + 子会话戳 + events 戳 + 勾选 refs → token。

        纳入**每个 ref 的 reasons**（不只是名集合）与**子会话 events.jsonl 戳**：
        子会话新增引用会改变父会话可达 ref 的 reasons（``fork_child_reference``）或
        子会话戳，两者任一变化都必须让旧 token 失效（#368 独立审查 P1-1）。
        ``selected_refs``（#368 P3-3）：本次确认要清理的 ref 集合——预览与执行的
        勾选不一致时旧 token 失效（防"换勾选拿旧 token 执行"）。
        """
        material = {
            "reachable": {
                ref: sorted(reachable[ref]["reasons"]) for ref in sorted(reachable)
            },
            "sizes": {ref: candidates[ref] for ref in sorted(candidates)},
            "pending_operations": pending,
            "children": {
                child_id: children_stamps[child_id]
                for child_id in sorted(children_stamps)
            },
            "events": stamp,
            "selected_refs": selected_refs,
        }
        blob = json.dumps(material, sort_keys=True, ensure_ascii=False).encode("utf-8")
        return hashlib.sha256(blob).hexdigest()

    def _artifact_dir_for(self, session_id: str) -> Path:
        return Path(self._settings.artifact_dir.strip()).resolve() / session_id

    def _list_local_artifacts(self, session_id: str) -> dict[str, int]:
        """本地 artifact 目录里的内容文件 ``{artifact_id: size}``（不计 .json 旁挂）。"""
        root = self._settings.artifact_dir.strip()
        if not root:
            return {}
        session_dir = Path(root).resolve() / session_id
        if not session_dir.is_dir():
            return {}
        return {
            entry.name: _file_size(entry)
            for entry in session_dir.iterdir()
            if ARTIFACT_ID_PATTERN.fullmatch(entry.name) and entry.is_file()
        }

    def _session_events_path(self, session_id: str) -> Path:
        """会话目录的 events.jsonl 路径（从 store 公开入口取，避免与 store 根布局漂移）。"""
        return self._store.events_path(session_id)

    def _progress_bytes(self, session_id: str) -> int:
        """该会话进度文件（``<项目根>/agent-progress/<sid>/progress.md``）字节数。"""
        events = self._store.read_events(session_id)
        root = session_cwd(events)
        if not root:
            return 0
        return _file_size(progress_paths(root, session_id).markdown)

    def _cleaned_path(self, session_id: str) -> Path:
        """cleaned 集合落盘路径：会话目录下 ``cleaned_artifacts.json``。"""
        return self._session_events_path(session_id).parent / "cleaned_artifacts.json"

    def _get_cleaned_artifacts(self, session_id: str) -> dict[str, int]:
        """已清理 artifact → 清理时的会话代际（最大 seq）；缺失 / 损坏 → 空（宽容读法）。

        #368 P3-1：内容寻址 id 会被同内容重建复用，"只增不减的 set" 无法区分
        "清理的原件"与"清理后重建又被外部删除的同 id 新件"。新格式 ``{ref: seq}``
        记录清理时刻的会话代际，投影侧与 creation 事件 seq 比较即可判别重建。
        旧格式（list，无代际）读成代际 0——保持对历史文件的宽容读法。
        """
        path = self._cleaned_path(session_id)
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if isinstance(raw, dict):
            return {
                ref: generation
                for ref, generation in raw.items()
                if isinstance(ref, str) and isinstance(generation, int)
            }
        if isinstance(raw, list):  # 旧格式：无代际信息
            return {item: 0 for item in raw if isinstance(item, str)}
        return {}

    async def _record_cleaned_artifacts(
        self, session_id: str, refs: list[str], generation: int
    ) -> None:
        await anyio.to_thread.run_sync(
            self._record_cleaned_blocking, session_id, list(refs), generation
        )

    def _record_cleaned_blocking(
        self, session_id: str, refs: list[str], generation: int
    ) -> None:
        """并集去重后原子写回 cleaned 记录（``{ref: 清理代际}``，tmp + os.replace）。"""
        path = self._cleaned_path(session_id)
        merged = dict(self._get_cleaned_artifacts(session_id))
        for ref in refs:
            merged[ref] = generation
        body = json.dumps(
            {ref: merged[ref] for ref in sorted(merged)}, ensure_ascii=False
        )
        path.parent.mkdir(parents=True, exist_ok=True)
        self._write_atomic(path, body.encode("utf-8"))

    @staticmethod
    def _write_atomic(path: Path, body: bytes) -> None:
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid4().hex[:8]}.tmp")
        try:
            tmp.write_bytes(body)
            os.replace(tmp, path)
        finally:
            with suppress(OSError):
                tmp.unlink()

    # ── 审批 ─────────────────────────────────────────────────────────

    async def resolve_approval(
        self,
        *,
        session_id: str,
        approval_id: str,
        approved: bool = True,
        decision: str | None = None,
        reason: str = "",
        policy_granularity: str | None = None,
    ) -> ApprovalDecision:
        """解析审批决策并唤醒 run 内阻塞的 callback（原 POST /approve）。

        `policy_granularity` 仅对 ``decision=approve_policy``（#684 第三档
        「以后都允许」）有意义，取值 ``exact`` / ``command``；缺省 ``None`` 由
        ``ApprovalResponse`` 归一为 ``exact``。其它决策忽略该值（不据此放行/安装）。

        返回 ApprovalDecision(decision, response)。
        异常：SessionNotFound / ApprovalQueueMissing / ApprovalRequestMissing /
              InvalidDecision / ApprovalAlreadyResolved。
        """
        self._validate_session_id(session_id)
        existing = await anyio.to_thread.run_sync(
            self._store.read_events, session_id
        )
        if not existing:
            raise SessionNotFound(f"session '{session_id}' not found")

        queue = self._approval_queues.get(session_id)

        requested = next(
            (
                e
                for e in existing
                if e.type == TOOL_APPROVAL_REQUESTED
                and e.data.get("approval_id") == approval_id
            ),
            None,
        )
        if requested is None and queue is None:
            raise ApprovalQueueMissing(
                f"session '{session_id}' has no interactive approval queue "
                "(permission_mode not interactive, or run already terminated)"
            )
        if requested is None:
            raise ApprovalRequestMissing(
                f"approval_id '{approval_id}' not found in session '{session_id}'"
            )

        if any(
            event.type == PERMISSION_RESOLVED
            and event.data.get("approval_id") == approval_id
            for event in existing
        ):
            raise ApprovalAlreadyResolved(
                f"approval_id '{approval_id}' already resolved"
            )
        if queue is None:
            # A durable request without a live resolver is stale state, not an unknown id.
            raise ApprovalAlreadyResolved(
                f"approval_id '{approval_id}' is stale; its queue is no longer active"
            )

        allowed = requested.data.get("allowed_decisions", [])
        if decision is not None:
            try:
                perm_decision = PermissionDecision(decision)
            except ValueError:
                raise InvalidDecision(
                    f"decision '{decision}' is not a valid PermissionDecision"
                ) from None
        else:
            perm_decision = (
                PermissionDecision.APPROVE_ONCE if approved else PermissionDecision.DENY
            )

        if allowed and perm_decision.value not in allowed:
            raise InvalidDecision(
                f"decision '{perm_decision.value}' not in allowed_decisions {allowed}"
            )

        # #684：粒度只认 exact / command 两档（F22 无模糊匹配）；非法值 = 违反契约，
        # 与非法 decision 同口径 422，绝不静默回落。缺省 None 由 ApprovalResponse
        # 归一为 exact。
        granularity: PolicyGranularity | None = None
        if policy_granularity is not None:
            try:
                granularity = PolicyGranularity(policy_granularity)
            except ValueError:
                raise InvalidDecision(
                    f"policy_granularity '{policy_granularity}' is not a valid "
                    "PolicyGranularity"
                ) from None

        response = ApprovalResponse(
            approved=(perm_decision != PermissionDecision.DENY),
            reason=reason,
            decision=perm_decision,
            policy_granularity=granularity,
        )
        try:
            ok = queue.resolve(approval_id, response)
        except KeyError:
            raise ApprovalAlreadyResolved(
                f"approval_id '{approval_id}' already resolved"
            ) from None
        if not ok:
            raise ApprovalAlreadyResolved(
                f"approval_id '{approval_id}' is no longer pending in its queue"
            )
        return ApprovalDecision(decision=perm_decision, response=response)

    # ── 恢复 ─────────────────────────────────────────────────────────

    @staticmethod
    def _raise_if_event_log_corrupt(session_id: str, integrity: EventLogIntegrity) -> None:
        """#565：events.jsonl 完整性闸门——恢复入口对损坏日志拒绝继续。

        三类（`EventLogCorruptError` docstring）：完整坏行 / seq 断层 / seq 重复。
        判定与文案的唯一 owner 是 `EventLogIntegrity.raise_if_corrupt`——#1516
        起启动恢复扫描（`recovery.scan`）也走同一个方法，两个写恢复事实的入口
        因此不可能对同一份日志给出不同判定（本方法只保留既有调用点的形状）。
        """
        integrity.raise_if_corrupt(session_id)

    async def _read_events_precheck(self, session_id: str) -> list[SessionEvent]:
        """只读恢复预检（#1082）：`recover` 与 `pending_decisions` 共用的五步前导。

        PORT DESIGN（#1082 票面依据）：DeepSeek Harness `session-format-catalog`
        的单一 restore-current 严格校验（坏记录/seq gap 不伪装成可恢复历史）+
        Pi SQLite backend 的 no-create 只读打开边界（读面不隐藏创建）——
        两个恢复入口用同一个完整性判据，今后只改一个副本导致的漂移
        （GET 把全坏日志报成 404、POST/GET 对同一日志给出不同错误）在机制上被消除。
        本仓复用既有 `read_events_report`，不引外部 codec。

        五步：校验 session ID → 确保 store → `read_events_report` →
        404/409 映射。零写入：不追加 SessionEvent、不迁移 Ledger、不创建
        协调器、不执行外部工具。不得用 `Session.load` 的"尽量可读"语义替换
        `read_events_report` 的完整性报告。

        边界：无文件或空文件且无损坏行 → SessionNotFound（404）；零可解析
        事件但有损坏行 → EventLogCorruptError（409）；部分可解析且有损坏行
        → 409；合法事件 → 返回已验证的事件列表。
        """
        self._validate_session_id(session_id)
        await self._ensure_stores()
        existing, integrity = await anyio.to_thread.run_sync(
            self._store.read_events_report, session_id
        )
        if not existing and not integrity.corrupt_lines:
            raise SessionNotFound(f"session '{session_id}' not found")
        # 全坏日志（零可解析事件 + 有损坏行）报 409 损坏而非 404（P3 残余修复，
        # BUG-011 同型）：「存在但全坏」不是「没有这个会话」，404 会把事实丢失
        # 掩蔽成不存在，引导重建而不是修复。真 404（文件不存在 / 空文件零损坏）不变。
        self._raise_if_event_log_corrupt(session_id, integrity)
        return existing

    async def recover(
        self,
        session_id: str,
        decisions: Sequence[ReconcileDecision] | None = None,
        *,
        defer_session_resumed: bool = False,
    ) -> list:
        """崩溃恢复（原 POST /recover）：RecoveryCoordinator 唯一入口。

        修复 dangling tool_call、按 Ledger 终态回填结果。待裁决的
        RUNNING/UNKNOWN/NEED_RECONCILE 行由 ``decisions`` **或**自动裁决结清
        （`#1327`）：不变量 #14 要的是"不伪造、不盲跑"，不是"必须有人点一下"。

        - ``decisions`` 给出时（#547 裁决合同，用户拍板 2026-10-03）：走用户显式裁决，
          五值词表（ReconcileVerdict，CONFIRM_SUCCESS / CONFIRM_FAILURE / RETRY /
          ABANDON / DEFER，复用既有词汇不造第二套）。目标合法性、防重复提交与
          覆盖性在**任何写入之前**预检完毕，被拒请求零副作用；裁决经
          ``DecisionsReconcileCallback`` 进入协调器既有的 token-CAS 提交链。
        - **未给** ``decisions``：注入 ``AutoReconcileCallback``，按操作类型自动定
          （只读 + ``replay_safe`` ⇒ RETRY；其余 ⇒ ABANDON 结清不重跑，合成一条
          可忽略的被动结果）。**不再 409**——成熟产品没有一家把"结果不确定"做成
          用户选择题（`#1327` 的三方调研），系统手里有确定性证据时更不该问。
          仍拿不准"要不要重跑"的判断保留在 ``replay_safe`` 这一维上（工具声明）。
        - ``decisions`` **只覆盖一部分**待裁决行：仍 409（机器可读清单）——**混合
          形态刻意拒绝**。用户显式指定了一部分而另一部分由代码代填，会让"这条裁决
          是谁下的"在审计上不可分辨；要么全显式、要么全自动。

        裁决 ≠ 副作用证据：外部事实核查由调用方自行完成。
        """
        from agent_harness.recovery.coordinator import (
            AutoReconcileCallback,
            DecisionsReconcileCallback,
            ReconcileVerdict,
            RecoveryCoordinator,
            RecoveryError,
        )

        existing = await self._read_events_precheck(session_id)

        # ── #547 裁决预检（先查账、后开工；被拒请求零写入）──────────────
        normalized: dict[str, ReconcileVerdict] = {}
        sources: dict[str, str] = {}
        for decision in decisions or ():
            try:
                verdict = ReconcileVerdict(decision.verdict)
            except ValueError:
                raise InvalidDecision(
                    f"裁决值 '{decision.verdict}' 不合法（tool_call_id="
                    f"{decision.tool_call_id}）：合法值 CONFIRM_SUCCESS / "
                    "CONFIRM_FAILURE / RETRY / ABANDON / DEFER"
                ) from None
            if decision.tool_call_id in normalized:
                raise InvalidDecision(
                    f"同一 tool_call_id 出现多条裁决（{decision.tool_call_id}）——"
                    "一次恢复里每个调用只能裁决一次（防重复提交）"
                )
            normalized[decision.tool_call_id] = verdict
            # #357 W-13（契约 3）：来源自陈可选，有值才留痕，绝不伪造。
            if decision.source is not None:
                sources[decision.tool_call_id] = decision.source

        pending = await self._reconcile_pending(session_id, existing)
        pending_ids = {item["tool_call_id"] for item in pending}
        for tool_call_id in normalized:
            if tool_call_id not in pending_ids:
                operation = await self._operation_ledger.get(session_id, tool_call_id)
                where = (
                    f"当前账面状态 {operation.state.value}"
                    if operation is not None
                    else "没有 Ledger 记录"
                )
                raise InvalidDecision(
                    f"裁决目标 '{tool_call_id}' 不是本会话待裁决的 Operation"
                    f"（{where}，可能已被其他恢复方结清）"
                )
        if normalized and not all(
            item["tool_call_id"] in normalized for item in pending
        ):
            # 只覆盖一部分 ⇒ 拒绝（零写入）。全空走自动裁决，全给走用户裁决；
            # 半给半自动会让审计分不清哪条裁决是人下的（`#1327`）。
            detail = ", ".join(
                f"{item['tool_name']}(tool_call_id={item['tool_call_id']})"
                for item in pending
            )
            raise RecoveryConflict(
                f"存在需要人工裁决的 UNKNOWN Operation（{detail}）：先 POST "
                "/api/sessions/{id}/recover 携带 decisions=[{tool_call_id, "
                "verdict}] 结清（verdict ∈ CONFIRM_SUCCESS / CONFIRM_FAILURE / "
                "RETRY / ABANDON / DEFER）；裁决前请先核查该调用的外部事实。"
                "不带 decisions 调用则按操作类型自动裁决（只读 + replay_safe "
                "⇒ 重跑，其余 ⇒ 记为未成功/结清（CANCELLED），不重跑）——"
                "自动与显式裁决不混用",
                pending_decisions=pending,
            )

        coordinator = RecoveryCoordinator(
            session_store=self._store,
            workspace_registry=self._workspace_registry,
            operation_ledger=self._operation_ledger,
            database_path=self._harness_db,
            # 显式裁决优先；未给时按操作类型自动裁决（`#1327`）。两者都是
            # ReconcileCallback，共用同一条 token-CAS 提交链与审计事件。
            reconcile_callback=(
                DecisionsReconcileCallback(normalized, sources=sources)
                if normalized
                else AutoReconcileCallback(self._replay_safe_map)
            ),
        )
        try:
            recovered = await coordinator.recover(
                session_id,
                defer_session_resumed=defer_session_resumed,
            )
        except RecoveryError as error:
            raise RecoveryConflict(str(error)) from error
        return recovered.events

    async def pending_decisions(self, session_id: str) -> list[dict]:
        """待人工裁决清单的只读出口（#1049，``GET /api/sessions/{id}/recovery``）。

        与 ``recover`` 409 的 ``pending_decisions`` **同源**（同一个
        ``_reconcile_pending``，无在途 run 时逐字段一致）：前端打开会话即可主动得知
        要裁决什么，不必先撞一次 409；重启扫描后事件流里没有待裁决信号时，这是唯一的读面。
        **零写入**：不建协调器、不迁移 Ledger、不追加事件。存在性 / 损坏判据与
        ``recover`` 的前导逐条相同（422 / 404 / 损坏 409）。
        会话有在途 run ⇒ 空：其 RUNNING 行是正在执行，不是待裁决——拿它提交裁决
        只会 422（``budget`` 投影的 ``reconcile.tool_call_ids`` 会把在途行算进去，
        所以不能当裁决清单用）。在途按本会话**与委派树根会话**判（#1051）：子代理
        跑在父 run 的 task 里，RunManager 按树根会话登记；用户直接续聊子会话时，run
        按子会话自身 id 登记，故两个 id 都判。续聊中不会再派生孙会话（#1053 已实测
        证伪），前提是当前子档位不带 delegate 且 ``main.max_depth=1``；放开任一条件
        时须改按祖先链判，见 #1053。#318 之前的旧子会话 ``session/started`` 里没有
        ``delegation_root_session_id`` 锚点，根会话 id 回退为自身 ⇒ 只按自身判定。
        读完 Ledger 后再判一次，挡住判定与读取之间新启动的 run。
        已接受的残余窗口：run 若在两次判定之间启动并完整跑完，两次都看不到它，读到的
        在途快照会被误列一次；提交裁决时 ``recover`` 按当时 Ledger 重新校验，不是
        待裁决的目标会被拒（422），不会误裁。
        与 ``recover`` 的 409 **刻意不同**：``recover`` 不判在途，在途时同样的
        RUNNING 行会进它的 409 ``pending_decisions``；这里返回空。两者只在无在途
        run 时逐字段一致——读面只报此刻可裁决的行。
        """
        existing = await self._read_events_precheck(session_id)
        run_owner_ids = {
            session_id,
            session_budget_key(existing, session_id=session_id),
        }

        def in_flight() -> bool:
            return any(
                self._run_manager.get_active(sid) is not None for sid in run_owner_ids
            )

        if in_flight():
            return []
        pending = await self._reconcile_pending(session_id, existing)
        return [] if in_flight() else pending

    async def _replay_safe_map(self, session_id: str) -> Mapping[str, bool]:
        """自动裁决（`#1327`）判据：``tool_name → replay_safe``。

        复用**既有**领域端口 ``ToolReconcileInfoProvider``（组合根在
        ``web/app.py`` 注入，实现在 ``assembly.root_registry_reconcile_info``，
        零副作用、与根 registry 名字投影同构）——不新造第二套工具注册表，
        也不让领域层去 import 组合层的类型（``tests/session/
        test_service_collaborators.py`` 的 R2 守卫钉着这条边界）。

        与 ``_reconcile_pending`` 的展示字段同源：那里把同一个 ``replay_safe``
        渲染成 ``default_action``，这里把它当**裁决判据**——同一份事实，两个
        消费方，不会漂移。

        未注入端口 ⇒ 空映射 ⇒ 全部落 ABANDON（fail-closed）：拿不到
        ``replay_safe`` 就绝不假设可安全重放（不变量 #14）。
        """
        if self._reconcile_info is None:
            return {}
        info_map = await self._reconcile_info(session_id)
        return {name: info.replay_safe for name, info in info_map.items()}

    async def _reconcile_pending(self, session_id: str, events: list) -> list[dict]:
        """待人工裁决的 Operation 清单（#547 的机器可读 409 载荷）。

        集合必须与 ``RecoveryCoordinator.recover`` 的 reconcile 分流**精确一致**
        （该分流是其唯一规则源）：悬空调用只认 RUNNING/UNKNOWN/NEED_RECONCILE
        （终态 + "副作用未证"标记的悬空行由协调器按 result_json 确定性合成，不需
        要裁决）；非悬空行按 ``storage.needs_reconcile`` 全量（#315 的未证形态）。
        终态三元组经既有懒导入通道复用协调器的 ``TERMINAL_STATES``（批次收口
        Spec 轴 P3-3 单源化：不再内联镜像，漂移在源头不可能发生）。

        #357 W-13（契约 1/2/6，修订 A）：每条增**只读展示字段**——
        ``default_action``（replay_safe 工具 → RETRY；否则 DEFER，#14 安全侧）、
        ``risk_level``、``probe{verifiable, suggested_action}``（逐字取工具既有
        ``ReconcileHint``）。展示不改裁决语义：仍是同一 409 载荷、同一
        ``decisions`` 合同；probe 绝不携带"已查到/未查到"结论——那是 UI 层用户
        核对后的如实自陈。端口未注入或工具名不在根 registry ⇒ fail-closed
        （DEFER/high + verifiable=false），绝不把未知工具渲染成可安全重试。
        """
        from agent_harness.recovery.coordinator import TERMINAL_STATES

        info_map: dict[str, ToolReconcileInfo] = {}
        if self._reconcile_info is not None:
            info_map = await self._reconcile_info(session_id)

        dangling_ids, _ = collect_dangling(events)
        operations = await self._operation_ledger.list_for_session(session_id)
        answered = {
            event.data.get("input_request_id")
            for event in events
            if event.type == USER_MESSAGE
            and isinstance(event.data.get("input_request_id"), str)
        }
        recoverable_constraint_calls = {
            (event.run_id, event.data.get("tool_call_id"))
            for event in events
            if event.type == USER_INPUT_REQUESTED
            and isinstance(event.data.get("request_id"), str)
            and event.data["request_id"] not in answered
            and isinstance(event.data.get("tool_call_id"), str)
            and event.data["tool_call_id"]
        }
        pending: list[dict] = []
        for operation in operations:
            if not needs_reconcile(operation):
                continue
            if (
                operation.state is OperationState.RUNNING
                and operation.tool_name in USER_INPUT_TOOL_NAMES
                and (operation.run_id, operation.tool_call_id)
                in recoverable_constraint_calls
            ):
                continue
            if (
                operation.tool_call_id in dangling_ids
                and operation.state in TERMINAL_STATES
            ):
                continue
            info = info_map.get(operation.tool_name)
            pending.append(
                {
                    "tool_call_id": operation.tool_call_id,
                    "tool_name": operation.tool_name,
                    "state": operation.state.value,
                    "default_action": "RETRY" if info and info.replay_safe else "DEFER",
                    "risk_level": "low" if info and info.replay_safe else "high",
                    "probe": {
                        "verifiable": info.verifiable if info else False,
                        "suggested_action": (
                            info.suggested_action if info else None
                        ),
                    },
                }
            )
        return pending

    async def scan_interrupted(self) -> list[InterruptionScanResult]:
        """进程启动扫描（T8 #138）：无终态 run 补记 ``run/interrupted`` + 强制 reconcile。

        返回被处理的 session 结论（无中断的 session 不出现在结果里）。
        单个 session 失败不抛出——扫描的职责是把全部中断如实标记出来。
        """
        from agent_harness.recovery.coordinator import AutoReconcileCallback
        from agent_harness.recovery.scan import scan_interrupted_sessions

        await self._ensure_stores()
        self._budget_recovery_failed_sessions.clear()
        results = await scan_interrupted_sessions(
            session_store=self._store,
            operation_ledger=self._operation_ledger,
            workspace_registry=self._workspace_registry,
            database_path=self._harness_db,
            session_budget_reader=(
                self._stores.delegation_tree_ledger.get_session_budget
            ),
            session_tool_result_recorder=(
                self._stores.delegation_tree_ledger.record_session_tool_call
            ),
            session_budget_ledger=self._stores.delegation_tree_ledger,
            # 与 recover() 同源：扫描期的 reconcile 也走自动裁决，否则重启扫描
            # 仍会把每个可自动结清的行标成「需人工确认」（`#1327`）。
            reconcile_callback=AutoReconcileCallback(self._replay_safe_map),
        )
        self._budget_recovery_failed_sessions.update(
            result.session_id for result in results if result.budget_recovery_failed
        )
        return results

    async def interrupted_recovery_rows(
        self, snapshot: list[InterruptionScanResult]
    ) -> list[dict]:
        """启动扫描快照 → 恢复列表行（#357 W-13 契约 5，只读富化，零写副作用）。

        数据源只有两份 durable 事实：lifespan 存下的扫描快照（``run/interrupted``
        已在扫描时落盘，本方法**绝不重跑** ``scan_interrupted``）+ 各 session 的
        事件流/映射/进度文件（全部只读）。每行四要素：上次 Task
        （``derive_task_state`` 口径，未定义时回落 ``first_user_message``）、
        无终态 run、工作目录锚（``session_cwd``，与进度文件同一锚）、进度文件
        版本（文件头 ``schema_version`` + ``source_event_seq``；缺失/不可读/
        schema 不匹配如实标，不伪造"最新"）。

        fail-safe（抄 Cline 默认亮 Resume）：快照行存在但状态读不出来（事件读
        失败 / 进度文件不可读）→ 该行 ``resume_available=true``——状态不可读时
        给安全侧 affordance，不做静默降级成"不可恢复"。
        """
        rows: list[dict] = []
        for result in snapshot:
            row: dict = {
                "session_id": result.session_id,
                "recovery": result.recovery.value,
                "detail": result.detail,
                "interrupted_runs": [
                    {
                        "run_id": run.run_id,
                        "interrupted_seq": run.interrupted_seq,
                        "step_id": run.step_id,
                        "agent_id": run.agent_id,
                    }
                    for run in result.interrupted
                ],
                # fail-safe 默认：恢复列表的"继续"闸门在前端加载顺序（07 §9），
                # 后端读不出状态时保持亮灯，绝不把"读不出"伪装成"不可恢复"。
                "resume_available": True,
            }
            try:
                events = await anyio.to_thread.run_sync(
                    self._store.read_events, result.session_id
                )
                task_state = derive_task_state(events)
                row["task"] = (
                    task_state.task_text
                    if task_state.defined and task_state.task_text
                    else next(
                        (
                            e.data["content"].strip()[:128]
                            for e in events
                            if e.type == USER_MESSAGE
                            and isinstance(e.data.get("content"), str)
                            and e.data["content"].strip()
                        ),
                        None,
                    )
                )
                cwd = session_cwd(events)
                row["workspace_root"] = cwd
                row["progress"] = (
                    await anyio.to_thread.run_sync(
                        read_progress_file_version, cwd, result.session_id
                    )
                    if cwd
                    else {"status": "missing", "reason": "无 cwd 锚"}
                )
            except Exception as error:  # noqa: BLE001 — 单行失败不拖垮整表，fail-safe 亮灯
                logger.warning(
                    "恢复列表：session=%s 状态读取失败（%s），按 fail-safe 呈现",
                    result.session_id, error,
                )
                row["task"] = None
                row["workspace_root"] = None
                row["progress"] = {"status": "unreadable", "reason": str(error)}
            rows.append(row)
        return rows

    async def scan_unfinished_forks(self) -> list[ForkScanResult]:
        """进程启动扫描（#555）：按 ``fork/in-progress`` 标记回收未完成 fork 残留。

        与 ``scan_interrupted`` 同一 lifespan、同一单进程假设；只回收 harness
        自建工件（暂存根 + 默认形态子工作区），child 的 JSONL/映射保留。
        """
        from agent_harness.recovery.scan import scan_unfinished_forks

        await self._ensure_stores()
        return await scan_unfinished_forks(
            session_store=self._store,
            workspace_registry=self._workspace_registry,
        )

    async def rebuild_message_queues(self) -> int:
        """按事件流重建内存队列镜像（ADR-0030 §4.8，D5）。返回重建的会话数。

        **不自动起 run**：进程刚起、没有客户端订阅，起了会被孤儿回收；用户不在场
        时自动跑 token 更不可接受。用户回到会话后前端据 `GET /queue` 显示「待发送 N」，
        点「立即发送」→ `POST /queue/flush`（或直接在会话里发消息，走同一条投递路径）。

        幂等：`restore` 是替换语义，重复执行得到同一集合。跨崩溃存活由事件流保证
        ——`message/queued` 本身就是 durable 事实，"队列还在"不依赖任何内存快照。

        代价与边界：这里对每个会话做一次全量事件读取（`list_session_ids` 的顺序即
        最近修改倒序）。重建只在启动时跑一次，耗时随会话总量线性增长。
        """
        await self._ensure_stores()
        session_ids = await anyio.to_thread.run_sync(self._store.list_session_ids)
        started = time.monotonic()
        rebuilt = 0
        for session_id in session_ids:
            events = await anyio.to_thread.run_sync(
                self._store.read_events, session_id
            )
            if not events:
                continue
            pending = undelivered_inputs(events)
            if not pending:
                continue
            queue_items = [
                QueuedMessage(
                    queue_id=item.input_id,
                    content=item.content,
                    session_id=session_id,
                    created_at=item.created_at,
                    revoke_fact_id=item.revoke_fact_id,
                    refutes_event_id=item.refutes_event_id,
                    protected_facts=item.protected_facts,
                    remember_as_procedural_rule=_has_procedural_rule_signal(
                        events, item.kind, item.input_id,
                    ),
                    attachments=item.attachments,
                    origin=item.origin,
                )
                for item in pending
                if item.kind == KIND_QUEUE
            ]
            steers = [
                SteerRequest(
                    steer_id=item.input_id,
                    content=item.content,
                    session_id=session_id,
                    run_id=item.run_id,
                    created_at=item.created_at,
                    revoke_fact_id=item.revoke_fact_id,
                    refutes_event_id=item.refutes_event_id,
                    protected_facts=item.protected_facts,
                    remember_as_procedural_rule=_has_procedural_rule_signal(
                        events, item.kind, item.input_id,
                    ),
                    attachments=item.attachments,
                )
                for item in pending
                if item.kind != KIND_QUEUE
            ]
            await self._message_queues.restore(
                session_id=session_id, queue_items=queue_items, steers=steers,
            )
            rebuilt += 1
            logger.info(
                "重启重建未投递输入：session=%s queue=%d steer=%d",
                session_id, len(queue_items), len(steers),
            )
        elapsed = time.monotonic() - started
        if session_ids:
            # 启动路径上的线性成本要可见：会话多了之后这里是最可能被感知的慢点。
            logger.info(
                "未投递输入重建完成：扫描 %d 个会话，命中 %d 个，耗时 %.2fs",
                len(session_ids), rebuilt, elapsed,
            )
        return rebuilt

    # ── 模型切换 / Fork（T7 #137）────────────────────────────────────

    async def change_model(
        self, *, session_id: str, provider: str, model_id: str
    ) -> ModelChange:
        """切换会话当前模型并写 ``model/changed``（PRD §2.3）。

        model_id 命中 catalog 条目名或上游模型名；provider 必须与条目一致
        （防止跨 provider 误选）。切换只写事件，不打断在途 run——下一轮
        run 经 ``resume_and_launch`` 从事件流派生当前模型生效。
        """
        from agent_harness.model.config import parse_model_catalog

        self._validate_session_id(session_id)
        existing = await anyio.to_thread.run_sync(
            self._store.read_events, session_id
        )
        if not existing:
            raise SessionNotFound(f"session '{session_id}' not found")

        target = resolve_model_target(self._settings, provider, model_id)
        if target is None:
            raise UnknownModel(
                f"未知模型: provider={provider!r} model_id={model_id!r}，可选: "
                f"{[(e.provider, e.name) for e in parse_model_catalog(self._settings)]}"
            )
        from agent_harness.model.provider_store import ProviderStore

        assert_model_resolvable(
            self._settings, target,
            ProviderStore.for_settings(self._settings),
        )
        # 在途 run 存在时用它的 Session 聚合追加（seq 不撞号 + listener 实时广播）；
        # 否则只读加载一个聚合。两条路径都只 append，不走 resume。
        #
        # 冲突重试（BUG-011）走 _apply_write_with_conflict_retry——404 / 409 /
        # 重试上界的判据与理由见该方法的 docstring（三条非 live 命令写路径
        # 直接调用它；另有 task 族公开命令经 _apply_task_handler 共享）。
        return await self._apply_write_with_conflict_retry(
            session_id,
            existing,
            lambda session: append_model_change(session, target),
        )

    async def change_permission_mode(
        self, *, session_id: str, permission_mode: str, auto_approve: bool
    ) -> PermissionChange:
        """会话内改权限档 + ``auto_approve`` 并写 ``permission/changed``（F18-A #282）。

        形态对齐 ``change_model``。两类约束是这段代码自己看不出来的：

        - **只 append、不打断在途 run**——生效时机 = 下一轮 run（机制见 ADR-0041 §1.2）；
        - **有未裁决审批时拒绝**（``PendingApprovalConflict`` → 409）：判据与语义见
          ADR-0041 §4.1，改档前先裁决（或取消）那条审批。

        非法档位 → ``InvalidDecision``（422，与创建路径同一判据）；会话不存在 → 404。
        """
        self._validate_session_id(session_id)
        try:
            mode = PermissionPolicy(permission_mode)
        except ValueError as exc:
            raise InvalidDecision(
                f"未知权限档: {permission_mode!r}，可选: "
                f"{[p.value for p in PermissionPolicy]}"
            ) from exc

        existing = await anyio.to_thread.run_sync(
            self._store.read_events, session_id
        )
        if not existing:
            raise SessionNotFound(f"session '{session_id}' not found")

        # 挂起审批闸门（ADR-0041 §4.1）：判据同 delete_session 的「④ 挂起审批」，但抛
        # PendingApprovalConflict 而非 ActiveRunConflict（语义可区分，见该异常 docstring）。
        queue = self._approval_queues.get(session_id)
        if queue is not None and queue.pending_ids():
            raise PendingApprovalConflict(
                f"session '{session_id}' has a pending approval; resolve it first"
            )

        change = PermissionChange(permission_mode=mode, auto_approve=auto_approve)
        # seq 重试循环与 change_model 共用 _apply_write_with_conflict_retry。
        return await self._apply_write_with_conflict_retry(
            session_id,
            existing,
            lambda session: append_permission_change(session, change),
        )

    # ── W-07（#351）：Task 交付状态命令/查询面 ─────────────────────────────
    # 校验与落盘判据住在 `session/task.py`（handler 硬校验，拒绝零事件；接受/
    # 释放走 expected_version CAS）；本类只做它职责内的两件事：会话存在性 +
    # store 写入路径（在途 run 挂 live 聚合，否则读快照 + seq 冲突重试——
    # 与 change_model/change_permission_mode 同款，编排单点见
    # ``_apply_write_with_conflict_retry`` 的 docstring）。
    # 错误以 TaskOutcome 返回（error_kind: shape/conflict），不抛领域异常——
    # HTTP 翻译在 web 层按 kind 走 422/409（spec 11 §6.1 口径）。

    async def refresh_progress_file(self, session_id: str) -> ProgressWriteOutcome | None:
        """W-05（#349）：项目可见进度文件 best-effort 刷新。

        progress.md 是 SessionEvent 的确定性投影（``session/progress.py``）——
        本方法只搬运：读事件 → ``session_cwd`` 单源锚取项目根 → 原子写。
        「写失败在任务状态可见」的解释性口径（审查 P3-1 钉住）：进度文件的
        **currency 自报**在文件头 ``source_event_seq``（消费方据它判新旧，不靠
        wall clock）；失败经 ``ProgressWriteOutcome.error_kind/reason`` 返回给
        编程调用方 + ``logger.warning`` 落日志，绝不污染调用点主流程（不变量 21
        同款容错）。无 cwd 锚（session/started 缺失）或空会话返回 None。

        调用点：create_and_launch（首次创建）、``_apply_task_and_refresh``
        （task 五命令成功后）、``on_run_terminal``（run 收口：里程碑/失败结论）。
        暂停前/压缩前触发点归 W-06/W-12（票面分工），届时复用本方法。
        """
        try:
            events = await anyio.to_thread.run_sync(self._store.read_events, session_id)
            if not events:
                return None
            cwd = session_cwd(events)
            if not cwd:
                return None
            if not Path(cwd).is_dir():
                # cwd 已被外部删除：进度文件无处可落，静默跳过——写入器的
                # mkdir(parents=True) 会把项目根一并复活，击败 #615/#624-1 的
                # WorkspaceNotFound 守卫（删除的 cwd 必须让下游如实报 404，
                # 不能被进度写入器悄悄重建；test_resume_amend 钉过的同款假绿）。
                return None
            return await anyio.to_thread.run_sync(
                write_progress_file, cwd, session_id, events
            )
        except SessionNotFound:
            return None
        except Exception:
            logger.warning(
                "进度文件刷新失败（session=%s）——文件保持上一版本，写失败可由"
                "下次触发点重试；不把旧文件说成最新",
                session_id,
                exc_info=True,
            )
            return None

    # ── W-06（#350）：进度文件重读对账与外部编辑冲突 ─────────────────────

    async def progress_file_status(
        self, session_id: str,
    ) -> ProgressVerification | None:
        """从磁盘重读 progress.md 并与 SessionEvent 投影对账（只读，零副作用）。

        返回 None = 无 cwd 锚（进度文件机制不适用于该会话）。外部编辑在场时
        返回 ``externally_edited`` + 字段级差异——**只是展示，绝不采信**：文件
        文本不进投影、不进权限（Runtime 权限只由 permission 事件决定）。
        证据 refs 的可读回校验（票面"仅允许引用可读回的 Artifact"）在此处做：
        store 按装配期同一选择器选取，读不到的 ref 记入
        ``unreadable_artifacts``（verifiable=False）。
        """
        self._validate_session_id(session_id)
        events = await anyio.to_thread.run_sync(self._store.read_events, session_id)
        if not events:
            raise SessionNotFound(f"session '{session_id}' not found")
        cwd = session_cwd(events)
        if not cwd or not Path(cwd).is_dir():
            return None
        verification = await anyio.to_thread.run_sync(
            verify_progress_file, cwd, session_id, events
        )
        if verification.status != PROGRESS_VERIFY_OK:
            return verification
        artifact_store = self._artifact_store_for(session_id)
        if artifact_store is None:
            return verification
        unreadable: list[str] = []
        for artifact_id in verification.evidence_artifact_ids:
            try:
                await artifact_store.load(artifact_id)
            except Exception:  # noqa: BLE001 — 任何读回失败都记为不可读（对账语义）
                unreadable.append(artifact_id)
        if unreadable:
            verification = replace(
                verification, unreadable_artifacts=tuple(unreadable),
                artifact_check="performed",
            )
        return verification

    def _artifact_store_for(self, session_id: str) -> Any | None:
        """进度对账用的 artifact 读回判据（与读路径同一选择器，无配置 = None）。"""
        from agent_harness.storage.artifact_select import select_artifact_store

        selection = select_artifact_store(self._settings, session_id)
        return selection.store if selection is not None else None

    async def progress_resolve_external_edit(
        self, session_id: str, *, action: str,
    ) -> tuple[ProgressVerification | None, str | None]:
        """解决外部编辑冲突（票面工作指令 2 的两个出口；HTTP 翻译在 web 层）。

        - ``discard``：用户丢弃手改——文件从服务端投影重写（事件流零改动）。
        - ``confirm``：用户把手改**确认为新用户指令**——先追加 USER_MESSAGE
          （无副作用追加路径，不启动任何 run），再从服务端投影重写文件。
          手改文本只以指令身份进事件流，绝不自动升格为授权/保护事实
          （不变量 #11：Runtime 权限只由 permission 事件决定）。

        返回 ``(verification, error_kind)``：error_kind 为 None = 成功；
        ``"conflict"`` = 没有待处理的外部编辑；``"shape"`` = action 非法；
        ``"no_anchor"`` = 无 cwd 锚。重写用 ``overwrite_external_edit=True``
        ——这是该旁路的唯一两个合法调用点。
        """
        if action not in ("discard", "confirm"):
            return None, "shape"
        events = await anyio.to_thread.run_sync(self._store.read_events, session_id)
        if not events:
            raise SessionNotFound(f"session '{session_id}' not found")
        cwd = session_cwd(events)
        if not cwd or not Path(cwd).is_dir():
            return None, "no_anchor"
        verification = await anyio.to_thread.run_sync(
            verify_progress_file, cwd, session_id, events
        )
        if verification.status != PROGRESS_VERIFY_EXTERNALLY_EDITED:
            return verification, "conflict"
        if action == "confirm":
            instruction = render_external_edit_instruction(verification)

            def _append_instruction(session: Session) -> object:
                # 无副作用追加（CONTEXT.md「无副作用追加」）：只落事件，不触发
                # Resume 副作用、不启动 run。
                return session.append(USER_MESSAGE, {
                    "content": instruction,
                    "origin": PROGRESS_CONFIRM_ORIGIN,
                })

            await self._apply_task_handler(session_id, _append_instruction)
            events = await anyio.to_thread.run_sync(
                self._store.read_events, session_id
            )
        await anyio.to_thread.run_sync(
            partial(
                write_progress_file, cwd, session_id, events,
                overwrite_external_edit=True,
            ),
        )
        return (
            await anyio.to_thread.run_sync(
                verify_progress_file, cwd, session_id, events
            ),
            None,
        )

    async def _apply_task_handler(
        self,
        session_id: str,
        handler: Callable[..., TaskOutcome],
        **kwargs,
    ) -> TaskOutcome:
        """把一个 task handler 套上「存在性 + live 聚合 + seq 重试」的写入路径。

        handler 在非 live 快照路径上可能因并发写者抢先落盘而抛 SeqConflict：
        重读快照重跑整个 handler（derive + 版本判定随之基于新快照，CAS 语义不
        因重试而放松）。live 路径由事件循环串行化，不重试。

        编排本体是 ``_apply_write_with_conflict_retry``（回退 404 / 409 与重试上界
        的判据与理由见该方法的 docstring）——直接调用点三条，经本方法共享的
        公开命令共九条。
        """
        self._validate_session_id(session_id)
        existing = await anyio.to_thread.run_sync(self._store.read_events, session_id)
        return await self._apply_write_with_conflict_retry(
            session_id, existing, lambda session: handler(session, **kwargs)
        )

    async def _apply_task_and_refresh(
        self, session_id: str, handler: Callable[..., TaskOutcome], **kwargs
    ) -> TaskOutcome:
        """task 命令成功后刷新进度文件（W-05 触发点：五命令共用一个钩子）。

        拒绝（零事件）不刷新——投影没变，写了也是同内容幂等跳过，省一次 I/O。
        """
        outcome = await self._apply_task_handler(session_id, handler, **kwargs)
        if outcome.ok:
            await self.refresh_progress_file(session_id)
        return outcome

    async def task_state(self, session_id: str) -> TaskState | None:
        """只读投影（`11 §6.1` 同类：不启动任何工作、零副作用）。

        未定义任务返回 None（web 层 404，不伪装成空状态）。
        """
        self._validate_session_id(session_id)
        events = await anyio.to_thread.run_sync(self._store.read_events, session_id)
        if not events:
            raise SessionNotFound(f"session '{session_id}' not found")
        state = derive_task_state(events)
        return state if state.defined else None

    async def task_definition(
        self,
        session_id: str,
        *,
        task_text: object,
        read_write_intent: object = None,
        criteria: object = None,
    ) -> TaskOutcome:
        return await self._apply_task_and_refresh(
            session_id,
            apply_task_definition,
            task_text=task_text,
            read_write_intent=read_write_intent,
            criteria=criteria,
        )

    async def task_acceptance_revision(
        self, session_id: str, *, criteria: object
    ) -> TaskOutcome:
        return await self._apply_task_and_refresh(
            session_id, apply_acceptance_revision, criteria=criteria
        )

    async def task_verification(
        self, session_id: str, *, item_id: object, value: object, evidence: object = None
    ) -> TaskOutcome:
        return await self._apply_task_and_refresh(
            session_id,
            apply_verification,
            item_id=item_id,
            value=value,
            evidence=evidence,
        )

    async def task_acceptance(
        self,
        session_id: str,
        *,
        decision: object,
        reason: object = None,
        expected_version: int,
    ) -> TaskOutcome:
        return await self._apply_task_and_refresh(
            session_id,
            apply_acceptance,
            decision=decision,
            reason=reason,
            expected_version=expected_version,
        )

    async def task_acceptance_release(
        self, session_id: str, *, reason: object = None, expected_version: int
    ) -> TaskOutcome:
        return await self._apply_task_and_refresh(
            session_id,
            apply_acceptance_release,
            reason=reason,
            expected_version=expected_version,
        )

    async def record_evidence(
        self, session_id: str, *, evidence: object
    ) -> EvidenceOutcome:
        """记录一条结构化证据（W-08 #352）：形状校验在 session/evidence.py handler。

        走与 task 命令同一套「存在性 + live 聚合 + seq 重试」写入路径；拒绝零事件。
        不刷新进度文件——progress 文档的 evidence 节只消费 artifact 事件，
        W-05 触发点不变（Scope lock：只动必须动）。
        """
        return await self._apply_task_handler(
            session_id, apply_evidence_recorded, evidence=evidence
        )

    async def evidence_state(self, session_id: str) -> dict | None:
        """只读证据投影 + 读取时陈旧求值（W-08 #352；零副作用）。

        未定义任务返回 None（web 层 404，不伪装成空状态）。只回服务端投影：
        每条证据带 ``freshness``（fresh/stale + 明确过期原因），客户端不推断。
        """
        self._validate_session_id(session_id)
        events = await anyio.to_thread.run_sync(self._store.read_events, session_id)
        if not events:
            raise SessionNotFound(f"session '{session_id}' not found")
        if not derive_task_state(events).defined:
            return None
        state = derive_evidence_state(events)
        if not state.by_criterion:
            return {"by_criterion": {}}
        root = session_cwd(events)
        covered = sorted(
            {
                item.path
                for records in state.by_criterion.values()
                for record in records
                for item in record.workspace_manifest.files
            }
        )
        current_manifest = await self._current_evidence_manifest(root, covered)
        # 懒惰求值（§9.5）：没有任何记录带 base_head 时不 spawn git 子进程——
        # 读接口不引入不必要的宿主副作用与延迟。
        needs_head = any(
            record.base_head is not None
            for records in state.by_criterion.values()
            for record in records
        )
        current_head = await self._git_head(root) if needs_head else None
        store = self._artifact_store_for(session_id)
        # cleaned 集一次预取（线程池）：免得每条缺失 artifact 的记录各读一次文件，
        # 同步磁盘 I/O 不进事件循环（与 delete_session 同一纪律）。
        needs_cleaned = any(
            record.artifact_ref
            for records in state.by_criterion.values()
            for record in records
        )
        cleaned: dict[str, int] = (
            await anyio.to_thread.run_sync(self._get_cleaned_artifacts, session_id)
            if needs_cleaned
            else {}
        )
        creation_seqs = _artifact_creation_seqs(events)
        event_tool_call_ids = _artifact_event_tool_call_ids(events)
        by_criterion: dict[str, list[dict]] = {}
        for criterion_id, records in state.by_criterion.items():
            items = []
            for record in records:
                readable: bool | None = None
                attribution_ok: bool | None = None
                artifact_cleaned = False
                if record.artifact_ref:
                    readable, attribution_ok, artifact_cleaned = (
                        await self._check_evidence_artifact(
                            store,
                            record,
                            session_id,
                            cleaned=cleaned,
                            creation_seqs=creation_seqs,
                            event_tool_call_ids=event_tool_call_ids,
                        )
                    )
                freshness = evaluate_evidence_freshness(
                    record,
                    current_manifest=current_manifest,
                    current_head=current_head,
                    artifact_readable=readable,
                    artifact_attribution_ok=attribution_ok,
                    artifact_cleaned=artifact_cleaned,
                )
                items.append(
                    {
                        **record.to_payload(),
                        "freshness": {
                            "status": freshness.status,
                            "reasons": list(freshness.reasons),
                        },
                    }
                )
            by_criterion[criterion_id] = items
        return {"by_criterion": by_criterion}

    async def _current_evidence_manifest(
        self, root: str | None, covered: list[str]
    ) -> EvidenceManifest | None:
        """当前工作区 manifest（容错：读不到 → None，fail-closed 判 stale）。

        已删除的覆盖文件不在本次清单里——``evaluate_evidence_freshness`` 会把
        "记录中有、当前缺失"报成明确的缺失原因（而不是笼统的"读不到"）。
        """
        if not root:
            return None
        base = Path(root)
        existing = [path for path in covered if (base / path).is_file()]
        try:
            return await anyio.to_thread.run_sync(
                compute_evidence_manifest, root, existing
            )
        except (OSError, ValueError):
            return None

    @staticmethod
    async def _git_head(root: str | None) -> str | None:
        """工作区仓库的当前 HEAD（只读；非 git 目录/执行失败 → None，如实）。

        命令构造走 ``tools/git.py::git_head_command``（白名单纪律：逐字固定、
        零插值、无 shell）；cwd 钉在工作区 root。
        """
        if not root:
            return None

        def _run() -> str | None:
            try:
                proc = subprocess.run(
                    git_head_command(),
                    capture_output=True,
                    text=True,
                    timeout=15,
                    check=False,
                    cwd=root,
                )
            except (OSError, subprocess.SubprocessError):
                return None
            head = proc.stdout.strip()
            return head if proc.returncode == 0 and head else None

        return await anyio.to_thread.run_sync(_run)

    async def _check_evidence_artifact(
        self,
        store,
        record,
        session_id: str,
        *,
        cleaned: dict[str, int] | None = None,
        creation_seqs: dict[str, int] | None = None,
        event_tool_call_ids: dict[str, str] | None = None,
    ) -> tuple[bool, bool | None, bool]:
        """证据 artifact 的可读回 + 归属校验 + "原件已清理"标记（#368 W-24）。

        - 可读回：``store.load`` 成功（content-hash 自证在实现里；
          KeyError/OSError → 不可读）。
        - 归属（#1722 事件优先、元数据兜底）：事件里该 ref 的 ``tool_call_id``
          为非空字符串时以其为准；事件缺失/字段为空 → 回落 ``artifact.tool_call_id``
          的对象元数据；两来源都无值 → 无法确认（None，fail-closed）；证据无
          ``tool_call_id`` → 跳过该维度。
        - cleaned（第三元组项）：``store.load`` 抛 ``KeyError``（不存在）且该 ref 在
          本会话 cleaned 记录里、**且清理之后没有再重建过同 id 原件**（该 ref 的
          最后一次 creation 事件 seq ≤ 清理代际）⇒ 原件是被**显式清理**的，而非
          从未存在 / 外部丢失 / 清理后同 id 重建又被外部删。其余分支恒 False。
          ``evaluate_evidence_freshness`` 消费它产出"原件已清理"枚举（与"不可读回/
          损坏"区分）。
        - ``session_id``：**请求会话** id（#368 P3-2）。兜底读 cleaned 时用它，
          不再依赖 ``record.task_session_id``——两者语义不必一致（记录里的
          task_session_id 是证据写入时的声明，未必等于本次投影的会话）。
        - ``cleaned`` / ``creation_seqs`` / ``event_tool_call_ids``：调用方已预取
          （事件循环外一次读完，免得每条记录各读一次文件/扫一遍事件）；不传则
          cleaned 自读、creation 视作无、creation 事件现场现扫（兼容旧调用）。
        """
        if store is None:
            return False, None, False
        try:
            artifact = await store.load(record.artifact_ref)
        except KeyError:
            cleaned_map = (
                cleaned
                if cleaned is not None
                else self._get_cleaned_artifacts(session_id)
            )
            generation = cleaned_map.get(record.artifact_ref)
            if generation is None:
                return False, None, False
            last_creation = (creation_seqs or {}).get(record.artifact_ref)
            is_cleaned = last_creation is None or last_creation <= generation
            return False, None, is_cleaned
        except OSError:
            return False, None, False
        if not record.tool_call_id:
            return True, True, False
        if event_tool_call_ids is None:
            events = await anyio.to_thread.run_sync(self._store.read_events, session_id)
            event_tool_call_ids = _artifact_event_tool_call_ids(events)
        tcid = event_tool_call_ids.get(record.artifact_ref) or artifact.tool_call_id
        if not tcid:
            return True, None, False
        return True, tcid == record.tool_call_id, False

    async def fork(
        self, *, session_id: str, from_seq: int, with_tail_summary: bool = False,
        sandbox_backend: str | None = None,
    ) -> str:
        """从 ``from_seq``（用户消息 seq）派生 child session，返回其 id（PRD §2.4）。

        复用 ``fork.py``，不重写。在途 run 拒绝（ActiveRunConflict），锚点非法
        → InvalidForkBoundary。HTTP 端点默认不生成 tail summary（无模型调用，
        确定性；CLI ``fork`` 仍可显式开启）。

        ``sandbox_backend``（`#1278`）：None = 继承父会话显式选择（父没选 ⇒
        部署默认）；显式值优先。透传给 ``fork_session``，本层不另造语义。

        child 继承父会话的当前模型：fork seed 按设计不含父 ``session/started``，
        不补一条 ``model/changed`` 的话，父创建时选的 catalog 模型会在 child 静默
        回落到默认链（切换过的父则会继承，语义不一致）。
        """
        from agent_harness.session.fork import ForkBoundaryError, fork_session

        self._validate_session_id(session_id)
        existing, integrity = await anyio.to_thread.run_sync(
            self._store.read_events_report, session_id
        )
        if not existing and not integrity.corrupt_lines:
            raise SessionNotFound(f"session '{session_id}' not found")
        # fork 是状态物化入口（P3 残余修复）：seed 逐字成为 child 的 durable
        # 历史（child 自包含、不依赖父存活），前缀坏行的事实缺口会被**永久
        # 物化**——与 recover/resume 同一闸门。replay/显示路径不装闸门是
        # #565 既定设计（容错读不 brick 显示，损坏有 WARNING 信号）。
        self._raise_if_event_log_corrupt(session_id, integrity)
        if self._run_manager.get_active(session_id) is not None:
            raise ActiveRunConflict("session has an active run; fork needs settled history")
        await self._ensure_stores()
        try:
            child = await fork_session(
                self._store,
                self._session_meta_store,
                session_id,
                boundary_user_message_seq=from_seq,
                workspace_registry=self._workspace_registry,
                # `#1278`：None = 继承父的显式选择；显式值优先。
                sandbox_backend=sandbox_backend,
                with_tail_summary=with_tail_summary,
                # `#318`：fork 谱系读父账行（只读；父零写入）。
                budget_ledger=self._stores.delegation_tree_ledger,
            )
        except ForkBoundaryError as error:
            raise InvalidForkBoundary(str(error)) from error
        inherit_parent_model(child, existing)
        # WS-2 / #152：fork child 继承了父的 header cwd（#151 AC4），所以它应当出现在
        # 父所属的项目里。attach 只加入**已注册**的项目：父是未命名会话（其目录未注册）
        # → child 也保持 Ungrouped，与父一致。SubAgent 子会话不走这里（内部子代理
        # 不进项目列表，见 ADR-0025 D6 说明）。
        if self._workspace_index is not None:
            await self._workspace_index.attach_session(child.session_id)
        return child.session_id

    # ── 内部方法 ─────────────────────────────────────────────────────

    @staticmethod
    def _validate_session_id(session_id: str) -> None:
        """委托公开函数 validate_session_id（保持调用方 self._validate_session_id 不变）。"""
        validate_session_id(session_id)

    async def _require_existing_session(self, session_id: str) -> SessionSummaryStats:
        """形态 + 存在性两道守卫，返回摘要；**顺序即契约**。

        1. 422 `InvalidSessionId` 必须最先，且先于 404——否则 `../x` 会先变成一个
           "不存在"，把一次路径穿越说成"这个会话没有"。
        2. 404 `SessionNotFound` 的判据与列表页**同一条**（`read_session_summary` 读得出
           内容），所以"操作得掉"与"看得见"永远一致。

        硬删（`delete_session`）与归档（`set_archived`）共用本方法：共享的是**契约**
        （同一判据、同一句文案、同一顺序），不是"省一次 I/O"——两边都要用返回值
        （删除要事件数）。一处改了另一处不会漂。
        """
        self._validate_session_id(session_id)
        await self._ensure_stores()
        summary = await anyio.to_thread.run_sync(
            self._store.read_session_summary, session_id
        )
        if summary is None or summary.event_count == 0:
            raise SessionNotFound(f"session '{session_id}' not found")
        return summary

    @staticmethod
    def _resolve_cwd(cwd: str) -> Path:
        """校验并规范化 `cwd`（ADR-0027 / #169 AC1），返回会话的操作目录。

        顺序即契约（PRD §4.1 第 2–4 行）：绝对形态 → 存在 → 是目录。绝对形态必须
        在 `realpath` **之前**判：`os.path.realpath("relative/dir")` 会按**进程当前
        工作目录**解析，把一次用户笔误变成"会话落在服务器启动目录"的静默锚定
        （与 `web/projects.py::_require_absolute_path` 同一类防护，共用
        `sandbox.paths.is_absolute_path`——平台分支只在这里定义一次）。

        形态判定之后用 `os.stat` 而不是 `os.path.exists` / `isdir`：后两者把
        `PermissionError` 之类**吞成 False**，于是一个"存在但读不到"的目录会被报成
        "目录不存在"（不诚实的 4xx 文案）；`os.stat` 让每种 errno 走到自己的分支。
        **不代创建**——路径不存在是用户的输入错误，不是"帮他把目录建出来"的信号
        （只有 `workspace` 名字那条路才由 Harness 创建目录）。
        """
        if not is_absolute_path(cwd):
            raise WorkspacePathInvalid(f"cwd 必须是绝对路径：{cwd!r}")
        if "\x00" in cwd:
            # 必须在 realpath 之前挡：POSIX 的 `realpath` 遇到 NUL 抛 `ValueError`
            # （不是 OSError），会穿透到 500。`_require_absolute_path` 早已有这道闸。
            raise WorkspacePathInvalid(f"cwd 含非法字符（NUL）：{cwd!r}")
        canonical = canonical_workspace_path(cwd)
        try:
            mode = os.stat(canonical).st_mode
        except FileNotFoundError as error:
            raise WorkspacePathInvalid(f"目录不存在：{canonical}") from error
        except PermissionError as error:
            raise WorkspacePathInvalid(f"无权限访问：{canonical}") from error
        except OSError as error:
            # 裸 OSError：非法字符 / 超长路径等（EINVAL / ENAMETOOLONG）。作者可控的
            # 路径换来 500 不诚实——这类 errno 本身就是"你给的路径不可用"。
            raise WorkspacePathInvalid(f"cwd 路径不可用：{canonical}") from error
        if not stat.S_ISDIR(mode):
            raise WorkspacePathInvalid(f"不是目录：{canonical}")
        return Path(canonical)

    def _validate_workspace_name(self, workspace: str | None) -> str | None:
        """workspace 名字校验（路径逃逸防护）。

        None → 返回 None（调用方用默认 session_id 目录，向后兼容）；
        单段相对名 → 返回该名字；绝对路径 / 盘符 / 含 / 或 \\ 的多段名 / "." ".." → 拒绝。
        必须在任何 mkdir / Session 落盘之前调用。
        """
        if workspace is None:
            return None
        candidate = PureWindowsPath(workspace)
        if (workspace.strip() in ("", ".", "..")
                or candidate.drive or candidate.root or candidate.is_absolute()
                or "/" in workspace or "\\" in workspace):
            raise WorkspaceNameInvalid(
                f"workspace 只接受单个目录名（不接受路径）：{workspace!r}"
            )
        resolved_root = self._workspaces_root.resolve()
        if not (resolved_root / workspace).resolve().is_relative_to(resolved_root):
            raise WorkspaceNameInvalid(
                f"workspace 越出 workspaces_root：{workspace!r}"
            )
        return workspace

    async def _build_approval_callback(
        self,
        *,
        interactive: bool,
        auto_approve_explicit: bool,
        permission_mode_explicit: bool,
        auto_approve: bool,
        session_id: str,
    ) -> ApprovalCallback | None | _InteractiveCallbackHolder:
        """构建审批 callback（三种路由；#423 起 interactive 判据含显式 auto_approve=false）。

        委托 ``session/approval.py`` 的模块级函数（候选 2）；把本层持有的
        settings / approval_queues 两处依赖显式传入，签名与调用点保持不变。
        """
        return _build_approval_callback_impl(
            interactive=interactive,
            auto_approve_explicit=auto_approve_explicit,
            permission_mode_explicit=permission_mode_explicit,
            auto_approve=auto_approve,
            approval_queues=self._approval_queues,
            session_id=session_id,
            approval_timeout_seconds=self._settings.approval_timeout_seconds,
        )

    def _attach_approval_queue_gc(self, run: ManagedRun, session_id: str) -> None:
        """run 终结时 GC approval_queue（防长期泄漏）。

        #545 review（A 轴 P1）身份校验：attach 时机在 build 之后，此刻 dict 里
        若有一份就是**本 run** 的队列；回调按对象身份比对后才 pop——接力
        （ADR-0030 §4.7）与立即续聊会在旧 run 的 done-callback 触发**之前**给
        下一个 run 注册新队列（共享同一 session_id 键），无条件按键 pop 会把
        下一个 run 的队列误删，其审批决策从此 404 直到 fail-closed 超时 deny。
        """
        _task = run.task
        own_queue = self._approval_queues.get(session_id)

        def _gc_approval_queue(_t):
            if self._approval_queues.get(session_id) is own_queue:
                self._approval_queues.pop(session_id, None)

        if _task is not None:
            _task.add_done_callback(_gc_approval_queue)

    # ── #526 A2/B1：会话级审批授权管理 + 工作流档切换 ──────────────────────
    async def revoke_approval_grant(
        self, session_id: str, approval_key: str
    ) -> dict[str, Any]:
        """撤回一条会话级审批授权（#526 A2）。

        守卫复用 `_require_existing_session`（422 先于 404）。追加
        `permission/approval-revoked`（last-wins，投影见 `derive_approval_grants`）；
        key 不存在时仍 200（幂等 no-op，返回 revoked=False）。
        """
        await self._require_existing_session(session_id)
        session = Session.load(
            self._store,
            session_id,
            workspace_registry=self._workspace_registry,
        )
        grants = derive_approval_grants(session.events)
        existed = approval_key in grants
        append_approval_revoke(session, approval_key)
        return {"id": session_id, "approval_key": approval_key, "revoked": existed}

    async def set_context_window(
        self, session_id: str, context_window: int
    ) -> dict[str, Any]:
        """切换会话上下文窗口挡位（#1197 项 1），**per-session 独立**。

        守卫复用 `_require_existing_session`（422 先于 404）；写入走
        `append_context_window_change`（**唯一**写入口，白名单在此再拦一道：
        即便调用方绕过 HTTP 的 pydantic 校验也写不进非法挡位）。追加
        `context/window-changed`（append-only，last-wins）；`ContextBuilder` 每次
        `build()` / `compact_now()` 现派生，**下一轮上下文构建即生效**，无需重建
        （与 `set_workflow_mode` 同款生效语义）。
        """
        await self._require_existing_session(session_id)
        session = Session.load(
            self._store,
            session_id,
            workspace_registry=self._workspace_registry,
        )
        append_context_window_change(session, context_window)
        return {"id": session_id, "context_window": context_window}

    async def set_workflow_mode(
        self, session_id: str, mode: WorkflowMode
    ) -> dict[str, Any]:
        """切换会话工作流档（#526 B1）。

        守卫复用 `_require_existing_session`（422 先于 404）。追加
        `workflow/mode-changed`（last-wins）；Executor 每次调用现派生
        `effective_workflow_mode`，切换立即生效，无需重建。
        """
        await self._require_existing_session(session_id)
        session = Session.load(
            self._store,
            session_id,
            workspace_registry=self._workspace_registry,
        )
        append_workflow_mode_change(session, mode)
        return {"id": session_id, "mode": mode.value}

    # ── #1359 阶段 1：持久目标对象（goal/changed）──────────────────────────
    def goal_activation(self, session_id: str) -> str:
        """进程内 activation 的**唯一**读点（``armed`` / ``disarmed``）。

        不落盘（见 ``_goal_armed`` 注释），所以它既不是事件也不是投影；GET 与
        POST 回执都从这里取，避免两处各写一份 ``"armed" if ... else``。
        """
        return "armed" if session_id in self._goal_armed else "disarmed"

    async def goal_state(self, session_id: str) -> dict[str, Any]:
        """只读目标投影 + 进程内 activation（`11 §6.1` 同类：零副作用）。

        未定义目标返回 ``defined=False`` 的快照而不是 404——"没有目标"是正常
        状态（与 ``task_state`` 返回 None 的分工不同：GET 端点总是 200）。
        """
        self._validate_session_id(session_id)
        events = await anyio.to_thread.run_sync(self._store.read_events, session_id)
        if not events:
            raise SessionNotFound(f"session '{session_id}' not found")
        state = effective_goal(events)
        return {
            "id": session_id,
            "goal": state.to_payload(),
            "activation": self.goal_activation(session_id),
        }

    async def set_goal(
        self,
        session_id: str,
        operation: str,
        *,
        objective: object = None,
        blocked_reason: object = None,
        max_goal_rounds: object = None,
        expected_revision: object = None,
    ) -> GoalOutcome:
        """目标生命周期命令（#1359 阶段 1）。

        守卫与写路径照抄 ``set_workflow_mode`` / ``task_definition``：形态 422 先于
        404；非 live 路径经 ``_apply_write_with_conflict_retry``（撞号重读重跑）。
        校验与 CAS 全在 ``append_goal_change``（唯一写入口）——拒绝 = 零事件。

        activation 是**命令的副作用而不是事件**（抄 dsh）：create/resume → armed；
        pause/complete/block/clear → disarmed；edit 不动。
        """
        self._validate_session_id(session_id)
        existing = await anyio.to_thread.run_sync(self._store.read_events, session_id)
        outcome = await self._apply_write_with_conflict_retry(
            session_id,
            existing,
            lambda session: append_goal_change(
                session,
                operation,
                objective=objective,
                blocked_reason=blocked_reason,
                max_goal_rounds=max_goal_rounds,
                expected_revision=expected_revision,
            ),
        )
        if outcome.ok:
            if operation in ("create", "resume"):
                self._goal_armed.add(session_id)
                # 决策 b：只有**显式 resume** 授予一轮额度；create 不授予——非
                # danger 档下创建后的首个终态同样撞审批闸门，就该 park。
                if operation == "resume":
                    self._goal_resume_round_allowance.add(session_id)
            elif operation in ("pause", "complete", "block", "clear"):
                self._goal_armed.discard(session_id)
                self._goal_resume_round_allowance.discard(session_id)
            await self.refresh_progress_file(session_id)
        return outcome

    # ── #1190：会话级约束管理面板（受保护事实查看 + 主动撤销）──────────────
    async def list_protected_facts(self, session_id: str) -> list[dict[str, Any]]:
        """投影本会话全量受保护事实（active/revoked/superseded），按来源 seq 倒序。

        面板数据面：状态值域钉死三值（`revoked` 由 `task/fact_revocation` 派生）；
        逐条带 `registered_at`（来源事件时间）与 `revoked_at` / `revoked_by`
        （撤销事件派生，无则 null）。**不做任何过滤或二次加工**——筛选属展示层
        （PRD 全局铁律：前端不维护第二套状态）。
        """
        await self._require_existing_session(session_id)
        events = await self.get_events(session_id)
        return project_protected_fact_rows(events)

    async def revoke_protected_fact(
        self, session_id: str, fact_id: str, *, revoked_by: str,
    ) -> dict[str, Any]:
        """主动撤销一条 active 受保护事实（#1190）。

        走会话级管理写入口（`session/approval.py::append_fact_revocation`，与
        `append_approval_revoke` 同口径）；追加 `task/fact_revocation` 事件，
        **不物理删除任何事件**（历史保留链）。同步路径：当前请求内完成，返回
        `{fact_id, status: "revoked", revoked_at}`。幂等：已 revoked → 原样回执
        （不重复落事件）。目标不存在 → `ProtectedFactNotFound`（404）；非 active
        （已被取代）→ `ProtectedFactNotRevocable`（409）。

        「读投影 → 判状态 → 追加事件」是**读-判-写**序列，须原子：否则同一 fact 的
        两个并发撤销请求会各自读到 `active`、各落一条 `task/fact_revocation`。用
        `RunManager` 的**每会话锁**取临界区（进程内互斥，同 `_resume_lock` 的既有
        口径；Web 层每请求新建服务实例，锁不能挂在本实例上）。
        """
        await self._require_existing_session(session_id)
        async with self._resume_lock(session_id):
            events = await self.get_events(session_id)
            fact = next(
                (item for item in derive_protected_facts(events) if item.fact_id == fact_id),
                None,
            )
            if fact is None:
                raise ProtectedFactNotFound(f"protected fact '{fact_id}' not found")
            if fact.status == "revoked":
                # 幂等：真值已是 revoked，不重复落事件。
                return {
                    "fact_id": fact_id,
                    "status": "revoked",
                    "revoked_at": fact.revoked_at,
                }
            if fact.status != "active":
                raise ProtectedFactNotRevocable(
                    f"protected fact '{fact_id}' is {fact.status}, not revocable"
                )
            session = Session.load(self._store, session_id)
            event = append_fact_revocation(session, fact_id, revoked_by=revoked_by)
            return {
                "fact_id": fact_id,
                "status": "revoked",
                "revoked_at": event.data.get("revoked_at") or event.time,
            }

    # ── #1191（Phase 2）：作用域三层（会话 / 项目 / 全局）──────────────────
    def _require_scoped_store(self) -> ScopedConstraintStore:
        store = self._scoped_constraint_store
        if store is None:
            # 装配错误，不是用户错误：Web 装配恒带规则层存储（`AppState`）。
            raise RuntimeError("当前装配没有项目/全局约束规则层存储")
        return store

    async def _session_project_key(
        self, session_id: str, events: list[SessionEvent],
    ) -> str | None:
        """会话项目键（#1191 §三.3）；取值口径见 `effective_project_key`（持久化优先）。

        **纯读**：没有持久化键时按 cwd 现场解析（票面 §三.3 允许的兜底），不写元数据。
        需要把解析结果落盘（存量会话首次被打开/登记的惰性补写）时显式再调
        `_record_session_project_key`——写入点从调用处可见，读取函数无默认副作用
        （审查 finding：getter 形状却默认写库）。
        """
        # 本读取依赖 `session_meta` 表存在；`send_message` 路径不像
        # `_require_existing_session` 那样已经确保过（幂等 no-op，不走 scoped 注解时
        # 无额外开销）。不确保则直构 service / 直播种会话的路径会 500。
        await self._ensure_stores()
        meta = await self._session_meta_store.get(session_id)
        persisted = meta.project_key if meta is not None else None
        return effective_project_key(persisted, session_cwd(events))

    async def _record_session_project_key(
        self, session_id: str, key: str | None,
    ) -> None:
        """把已解析的会话项目键惰性补写进元数据（§三.3：只记一次，之后不再解析）。

        仅在元数据行存在且尚无键时写一次（存量会话首次被打开/登记的补写通道）；
        `key is None`（非 git 目录）不写，行缺失（直构 service 的调用方）不写。
        补写走 `set_project_key` 单列更新——不用 `upsert`，避免既有全行 upsert 调用方
        把已补写的值静默抹成 NULL。
        """
        if key is None:
            return
        await self._ensure_stores()
        meta = await self._session_meta_store.get(session_id)
        if meta is None or meta.project_key is not None:
            return
        try:
            await self._session_meta_store.set_project_key(session_id, key)
        except KeyError:  # pragma: no cover —— get 命中过，补写时行被删的极窄竞态
            pass

    async def effective_constraints(self, session_id: str) -> dict[str, Any]:
        """返回本会话实际可见的约束全集（三 scope 合流），附 scope 与覆盖关系（#1191）。

        合流：会话投影（全状态，来源事件时间）× 本项目（规则层）× 全局（规则层）。
        同一 fact_id 至多出现一次（三 scope 的 id 前缀天然不同，仍去重兜底）。
        `overridden_by`：非会话级条目被**更高优先级同文**（type 相同且 value 去首尾
        空白后逐字相等）的 active 条目覆盖时，填覆盖方 fact_id（会话＞项目＞全局）；
        注入侧据此过滤（见 `context/builder.py`）。
        `project` 为当前会话项目键与展示标注；非 git 目录会话为 None（前端不渲染
        PROJECT 组，票面 §五.5）。
        """
        await self._require_existing_session(session_id)
        events = await self.get_events(session_id)
        time_by_event_id = {event.event_id: event.time for event in events}
        session_rows: list[dict[str, Any]] = [
            {
                "fact_id": fact.fact_id,
                "type": fact.type,
                "value": fact.value,
                "status": fact.status,
                "source_event_id": fact.source_event_id,
                "source_seq": fact.source_seq,
                "registered_at": time_by_event_id.get(fact.source_event_id),
                "revoked_at": fact.revoked_at,
                "revoked_by": fact.revoked_by,
                "scope": ConstraintScope.SESSION.value,
            }
            for fact in derive_protected_facts(events)
        ]

        project_key = await self._session_project_key(session_id, events)
        # 面板首开是存量会话的惰性补写通道（§三.3：只记一次）。
        await self._record_session_project_key(session_id, project_key)
        project_rows: list[dict[str, Any]] = []
        global_rows: list[dict[str, Any]] = []
        if project_key is not None:
            for constraint in self._require_scoped_store().list(
                ConstraintScope.PROJECT.value, project_key=project_key
            ):
                project_rows.append(_scoped_constraint_row(constraint))
        for constraint in self._require_scoped_store().list(
            ConstraintScope.GLOBAL.value
        ):
            global_rows.append(_scoped_constraint_row(constraint))

        rows = _merge_effective_rows(session_rows, project_rows, global_rows)
        project_meta = (
            {"label": project_label_for_key(project_key)}
            if project_key is not None
            else None
        )
        return {"facts": rows, "project": project_meta}

    async def revoke_scoped_constraint(
        self, fact_id: str, *, scope: str, session_id: str, revoked_by: str | None,
    ) -> dict[str, Any]:
        """撤销一条项目/全局级约束（规则层，历史保留链；幂等）。

        `scope` 只接受 `project|global`（会话级走 `revoke_protected_fact`）。project
        作用域的项目键从**会话**（`session_id`）现场解析——不让请求体自带项目键
        （防伪，与 `TrustedMemoryIdentity` 同立场）。目标不存在 → `ProtectedFactNotFound`
        （404）；会话没有项目键却要撤项目级 → 404（该会话看不到项目级约束）。
        """
        if scope not in _SCOPED_SCOPE_VALUES:
            raise ProtectedFactReferenceInvalid(
                f"unsupported revoke scope: {scope!r}"
            )
        await self._require_existing_session(session_id)
        store = self._require_scoped_store()
        project_key: str | None = None
        if scope == ConstraintScope.PROJECT.value:
            events = await self.get_events(session_id)
            # 纯读口径：撤销自身失败（404）时不在元数据上留下写。
            project_key = await self._session_project_key(session_id, events)
            if project_key is None:
                raise ProtectedFactNotFound(f"protected fact '{fact_id}' not found")
        existing = store.get(scope, fact_id, project_key=project_key)
        if existing is None:
            raise ProtectedFactNotFound(f"protected fact '{fact_id}' not found")
        updated = store.revoke(
            scope,
            fact_id,
            project_key=project_key,
            revoked_by=revoked_by,
            revoked_at=datetime.now(UTC).isoformat(timespec="milliseconds"),
        )
        return {
            "fact_id": fact_id,
            "status": "revoked",
            "revoked_at": updated.revoked_at if updated is not None else None,
        }


def _scoped_constraint_row(constraint: ScopedConstraint) -> dict[str, Any]:
    """规则层记录 → 面板行（无会话来源事件，`source_*` 为 None）。"""
    return {
        "fact_id": constraint.fact_id,
        "type": constraint.type,
        "value": constraint.value,
        "status": constraint.status,
        "source_event_id": None,
        "source_seq": None,
        "registered_at": constraint.registered_at,
        "revoked_at": constraint.revoked_at,
        "revoked_by": constraint.revoked_by,
        "scope": constraint.scope,
    }


def _merge_effective_rows(
    session_rows: list[dict[str, Any]],
    project_rows: list[dict[str, Any]],
    global_rows: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """三 scope 合流 + 覆盖计算（会话＞项目＞全局）。

    - 去重：同一 `fact_id` 只留第一条（防装配异常导致的重复）。
    - `overridden_by`：非会话级 active 条目，被更高优先级 scope 里 type 相同且
      normalized value 相等的 **active** 条目覆盖时填其 fact_id；否则 None。
    - 覆盖判据（归一 + 匹配）走 `scoped_constraints` 的**单一 owner**
      （`normalized_fact_value` / `covering_fact_id`），与注入侧同源（审查 finding S-b1）。
    """
    active_session = [
        (row["type"], normalized_fact_value(row["value"]), row["fact_id"])
        for row in session_rows
        if row["status"] == "active"
    ]
    active_project = [
        (row["type"], normalized_fact_value(row["value"]), row["fact_id"])
        for row in project_rows
        if row["status"] == "active"
    ]

    merged: list[dict[str, Any]] = []
    seen: set[str] = set()

    def emit(row: dict[str, Any], overridden_by: str | None) -> None:
        if row["fact_id"] in seen:
            return
        seen.add(row["fact_id"])
        merged.append({**row, "overridden_by": overridden_by})

    for row in session_rows:
        # 会话级不被任何东西覆盖（最高优先级）。
        emit(row, None)
    for row in project_rows:
        covering_id = covering_fact_id(
            row["type"], normalized_fact_value(row["value"]), active_session
        )
        emit(row, covering_id)
    for row in global_rows:
        numeric = normalized_fact_value(row["value"])
        covering_id = covering_fact_id(
            row["type"], numeric, active_session
        ) or covering_fact_id(row["type"], numeric, active_project)
        emit(row, covering_id)
    return merged


def project_protected_fact_rows(events: list[SessionEvent]) -> list[dict[str, Any]]:
    """把 `derive_protected_facts` 的全量投影转成约束管理面板行（#1190）。

    - `registered_at` 取来源事件时间（事件流是时间的唯一来源）；
    - `revoked_at` / `revoked_by` 由 derive 从 `task/fact_revocation` 事件派生
      （无则 null）；
    - 按来源 `source_seq` 倒序（同一来源事件的多条事实按 `fact_id` 定序，
      保证排序稳定、可复现）。

    **不做过滤**：面板的"状态/类型"筛选是展示层职责（前端不维护第二套状态）。
    """
    time_by_event_id = {event.event_id: event.time for event in events}
    rows = [
        {
            "fact_id": fact.fact_id,
            "type": fact.type,
            "value": fact.value,
            "status": fact.status,
            "source_event_id": fact.source_event_id,
            "source_seq": fact.source_seq,
            "registered_at": time_by_event_id.get(fact.source_event_id),
            "revoked_at": fact.revoked_at,
            "revoked_by": fact.revoked_by,
        }
        for fact in derive_protected_facts(events)
    ]
    rows.sort(key=lambda row: (row["source_seq"], row["fact_id"]), reverse=True)
    return rows


# ── 公开符号重导出（候选 2 纯结构重构）────────────────────────────────
# 异常 / 模型切换领域逻辑已移到兄弟模块，这里统一 re-export，
# 使 `from agent_harness.session.service import X` 等既有导入路径全部不变。

__all__ = [
    "ActiveRunConflict",
    "AmendOptions",
    "ApprovalAlreadyResolved",
    "ApprovalDecision",
    "ApprovalQueueMissing",
    "ApprovalRequestMissing",
    "CompactionConcurrentWrite",
    "CompactionInProgress",
    "EventLogCorruptError",
    "InvalidDecision",
    "InvalidForkBoundary",
    "InvalidSessionId",
    "LaunchResult",
    "ModelChange",
    "ModelTarget",
    "NoCompactableEarlyTurn",
    "PendingApprovalConflict",
    "PermissionChange",
    "QueueItemNotFound",
    "RecoveryConflict",
    "SendMessageResult",
    "SessionNotFound",
    "SessionService",
    "SessionServiceError",
    "SteerTargetNotFound",
    "StreamReconnectHandle",
    "UnknownModel",
    "WorkspaceNameInvalid",
    "_InteractiveCallbackHolder",
    "append_model_change",
    "assert_model_resolvable",
    "current_model_selection",
    "current_reasoning_effort",
    "inherit_parent_model",
    "pending_user_input_pause",
    "project_protected_fact_rows",
    "resolve_model_target",
    "validate_session_id",
]
