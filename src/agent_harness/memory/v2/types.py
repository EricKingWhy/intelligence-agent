"""Memory V2 记录契约：typed envelope、per-kind 判别 payload、生命周期枚举。

# 契约来源

- `docs/PRD_PRODUCTION_LONG_TERM_MEMORY_V2.md` §4（产品模型）与 §6.1（durable envelope）
- GitHub Issue #297 / MEM-V2-1（R1、R2、R5、R6、R8）

# 与 V1 的关系（本模块是**新增**，不是替换）

- V1 = `agent_harness.memory.types.MemoryEntry` + `MemoryScope`(USER/SESSION)，
  它由 #156/#158/#159 冻结，并在 MEM-V2-7 clean-slate cutover 之前**继续运行**
  （#297 的 Must Not Do：不改 V1 行为、不激活 V2 自动写回、不删任何真实记忆）。
- #1495（裁决 7 / 第 6 步）起本模块**没有** scope / project / tenant / user 任何沿记录
  传播的归属字段：当前事实的唯一载体是两个内容文件（MEMORY.md / USER.md），
  `target_for(kind, tier)` 决定写哪个文件。旧三元键只作为只读迁移档案里的来源标签。
- `session` 在任何情况下都**不是**记忆归属（PRD §12：旧假设"SERVER 侧 session 记忆
  是长期记忆的一个档位"已被本 PRD 明确取代）。`source_session_id` 只是 provenance（R6）。

# 校验哲学：fail closed（§6.1）

未识别的枚举值、缺失的必需字段、超出上界的 content、kind 与 payload 不匹配，
以及非法 tier 组合——全部**拒绝且不写入**。
契约模型一律 `extra="forbid"`：为索引或迁移服务的内部字段属于**存储层**，
不得混进契约模型（否则"模型输出里多带一个字段"会静默变成"合法记录"）。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

#: PRD §6.1 钉死的信封版本字面量。改它等于换契约，必须走新的 PRD/ADR。
SCHEMA_VERSION_V2 = 2

#: §6.1 `content` 上界（Unicode 字符，即 Python `len` 的口径）。
CONTENT_MAX_CHARS = 500

#: §6.1 `evidence[].excerpt` 上界（Unicode 字符）。
EVIDENCE_EXCERPT_MAX_CHARS = 300

#: per-kind payload 字段的上界。PRD 只钉了 content/evidence 的上界，未钉 payload 字段；
#: 这里收在 content 同一量级，是为了让"把整段对话塞进 payload 绕过 content 限制"不成立。
#: 收紧（而非放宽）不违反 §6.1 的"不得弱化或替换固定字段"。
PAYLOAD_FIELD_MAX_CHARS = 500


class MemoryKind(str, Enum):
    """§4.1：三种有长期价值的记忆形态。没有"其他"档——不吻合就应当 abstain。"""

    SEMANTIC = "semantic"
    EPISODIC = "episodic"
    PROCEDURAL = "procedural"


class MemoryTier(str, Enum):
    """§4.2：访问层级，不是第二份真相；两者共用同一批记录与生命周期。"""

    PROFILE = "profile"
    COLLECTION = "collection"


class MemoryRoutingRetired(ValueError):
    """旧的身份 / scope 路由参数已被移除（#1495 第 6 步）。

    刻意是**异常**而不是"当成没传"：把 `scope=project` 静默降级成全局查询会让调用方
    以为自己在查一个受限集合，实际拿到的是全部当前事实——那正是本票要取消的
    "跨旧身份无声混合"。错误信息点名被移除的参数与替代读法。
    """

    def __init__(self, *names: str) -> None:
        retired = ", ".join(sorted(names)) or "scope"
        super().__init__(
            f"memory routing parameter(s) retired: {retired}. "
            "Current memory is the set of approved entries in MEMORY.md / USER.md; "
            "read them without identity or scope filters."
        )
        self.retired = tuple(sorted(names))

    @classmethod
    def reject_if_present(cls, **params: object) -> None:
        """任何非 `None` 的旧参数都抛错（`None` 等价于"没传"，兼容既有调用面）。"""
        present = [name for name, value in params.items() if value is not None]
        if present:
            raise cls(*present)


class MemoryStatus(str, Enum):
    """§6.1 的生命周期状态。

    #297 只**产生** `active` / `superseded` / `invalidated`；`deleted` 是 tombstone
    契约的占位（§6.1 "deleted tombstones retain hash only"），其实现在 MEM-V2-7
    的删除路径里——#297 的 Must Not Do 明令不实现删除/tombstone API。
    """

    ACTIVE = "active"
    SUPERSEDED = "superseded"
    INVALIDATED = "invalidated"
    DELETED = "deleted"


class SourceType(str, Enum):
    """§4.4：来源权威。`user_edit` 是 R8 的"用户权威"在契约里的表达——
    后续票据据此阻止助手/工具证据单独推翻或失效一条用户编辑过的记忆。
    """

    AUTOMATIC = "automatic"
    EXPLICIT_COMMAND = "explicit_command"
    USER_EDIT = "user_edit"


class SemanticCategory(str, Enum):
    """§4.1：semantic 的四个类目。"""

    PREFERENCE = "preference"
    PROFILE = "profile"
    PROJECT_FACT = "project_fact"
    CONSTRAINT = "constraint"


class _PayloadBase(BaseModel):
    """payload 的公共配置：不可变、拒绝额外字段。

    `kind` 字面量同时是判别器的键（`Field(discriminator="kind")`），所以"种类"这件事
    在 payload 与信封上各写了一次；信封侧的一致性由 `MemoryRecordV2` 的 after-validator
    强制，而不是靠调用方自觉。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)


class SemanticPayload(_PayloadBase):
    """§4.1：稳定偏好 / 画像事实 / 项目事实 / 约束 / 已被接受的更正。"""

    kind: Literal["semantic"] = "semantic"
    subject: str = Field(min_length=1, max_length=PAYLOAD_FIELD_MAX_CHARS)
    fact: str = Field(min_length=1, max_length=PAYLOAD_FIELD_MAX_CHARS)
    category: SemanticCategory


class EpisodicPayload(_PayloadBase):
    """§4.1：可复用的"情境 → 行动 → 结果 → 教训"。"""

    kind: Literal["episodic"] = "episodic"
    situation: str = Field(min_length=1, max_length=PAYLOAD_FIELD_MAX_CHARS)
    action: str = Field(min_length=1, max_length=PAYLOAD_FIELD_MAX_CHARS)
    outcome: str = Field(min_length=1, max_length=PAYLOAD_FIELD_MAX_CHARS)
    lesson: str = Field(min_length=1, max_length=PAYLOAD_FIELD_MAX_CHARS)


class ProceduralPayload(_PayloadBase):
    """§4.1：可复用的操作规则 / 已被验证成功的过程。"""

    kind: Literal["procedural"] = "procedural"
    trigger: str = Field(min_length=1, max_length=PAYLOAD_FIELD_MAX_CHARS)
    procedure: str = Field(min_length=1, max_length=PAYLOAD_FIELD_MAX_CHARS)
    success_condition: str = Field(min_length=1, max_length=PAYLOAD_FIELD_MAX_CHARS)


#: §4.1 的判别联合。未识别的 `kind` 值在解析期即失败（不会落到任何分支）。
MemoryPayload = Annotated[
    SemanticPayload | EpisodicPayload | ProceduralPayload,
    Field(discriminator="kind"),
]


class EvidenceItem(_PayloadBase):
    """§6.1：一条证据摘录。`excerpt` 上界 300；tombstone 只留 `hash`（excerpt 置空）。

    `role` 刻意是自由字符串而不是枚举：PRD 只钉了形状 `{role, excerpt, hash}`，
    没有给合法值集合。把未规定的值域硬编成枚举会造出"PRD 没要求的第二个契约"，
    并在上游多带一个角色名时报错。
    """

    role: str = Field(min_length=1, max_length=64)
    excerpt: str = Field(default="", max_length=EVIDENCE_EXCERPT_MAX_CHARS)
    hash: str = Field(min_length=1)


def assert_kind_tier_payload_contract(
    *, kind: MemoryKind, tier: MemoryTier, payload: MemoryPayload,
) -> None:
    """§4.1/§4.2 里**不依赖 scope/project** 的组合规则子集。

    单独抽出是因为它有**三个**消费者：完整信封与 formation 候选（经
    `assert_content_contract`），以及显式写入工具的 args 模型——后者在模型
    参数面 scope 还没定，只能先拦模型可控的组合，让报错经执行器回模型自纠，
    而不是走进 execute 后被防泄漏分支吞成通用文案。

    每条都以 `ValueError` 结束（pydantic 会包成 ValidationError），并带上足以定位的
    字段值——这是给"校验失败"留证据，不是给调用方做控制流。
    """
    if payload.kind != kind.value:
        raise ValueError(f"payload kind {payload.kind!r} does not match record kind {kind.value!r}")
    if tier is MemoryTier.PROFILE and kind is not MemoryKind.SEMANTIC:
        # §4.2：profile 是"每次可自动注入的紧凑画像"，只有 semantic 能进。
        raise ValueError(f"profile tier requires semantic kind, got {kind.value!r}")


def assert_content_contract(
    *, kind: MemoryKind, tier: MemoryTier, payload: MemoryPayload,
) -> None:
    """§4.1/§4.2/§4.3 里"单字段看不出错"的组合规则。

    抽成模块级函数是因为有**两个**消费者：完整信封（`_MemoryContentFields`）与
    #298 的 formation 候选（`formation.FormationCandidate`）。候选是"还没被运行时
    补齐身份与版本的信封"，它必须受同一套组合规则约束——各写一份会让"模型多报一个
    profile 档位的 episode"从一个入口被挡住、从另一个入口放进来。
    """
    assert_kind_tier_payload_contract(kind=kind, tier=tier, payload=payload)
    # #1495：scope/project 组合规则随路由一起退役。剩下的是**内容**规则：
    # profile 是"每次可自动注入的紧凑画像"，只能承载 semantic（上面已拦）；
    # 写入哪个文件由 `markdown_store.target_for(kind, tier)` 决定，不再有第二套归属谓词。


class _MemoryContentFields(BaseModel):
    """信封里"由内容决定、与生命周期无关"的那部分字段，draft 与 record 共用。

    单独抽出来是因为 §4.1/§4.2/§4.3 的组合规则必须在**写入前**就生效：
    如果只有完整 envelope 校验它们，调用方就必须先瞎编一个 id/version/timestamp
    才能让记录过校验——那等于把服务器拥有的字段变成调用方的输入。
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: MemoryKind
    tier: MemoryTier = MemoryTier.COLLECTION
    content: str = Field(min_length=1, max_length=CONTENT_MAX_CHARS)
    payload: MemoryPayload
    # `ge`/`le` 对 `inf` / `-inf` / `nan` 同样失败（`nan` 与任何数比较均为假 ⇒ 不满足 `ge`），
    # 所以不需要额外的 `allow_inf_nan=False`；三者的反控测试在 `test_v2_types.py`。
    importance: float = Field(ge=0.0, le=1.0)
    strength: float = Field(ge=0.0, le=1.0)
    source_type: SourceType
    source_session_id: str | None = None
    source_event_ids: list[str] = Field(default_factory=list)
    evidence: list[EvidenceItem] = Field(min_length=1)

    def _check_common_contract(self) -> None:
        """组合规则：§4.1/§4.2/§4.3 的共用部分 + 本层独有的 provenance 规则。"""
        assert_content_contract(kind=self.kind, tier=self.tier, payload=self.payload)
        if not self.source_event_ids and not (
            self.source_type is SourceType.USER_EDIT and self.source_session_id is None
        ):
            # §6.1 原文："Non-empty ... may be empty **only** for direct UI edits without a
            # session" ⇒ 豁免是**合取**：既要 `user_edit`，又要**没有会话**。UI 上的直接编辑
            # 可能压根没有会话，那才指不出事件；一旦带上了 `source_session_id`，事件就在那个
            # 会话里，`user_edit` 这个来源类型不再是豁免理由。
            # `automatic`（推断出来的）与 `explicit_command`（会话里下的命令）都指得出事件，
            # 也必须指得出——空 provenance 的记忆无法被审计，也就无法被撤回。
            raise ValueError(
                f"{self.source_type.value} source requires at least one source_event_id "
                "(provenance may be empty only for a sessionless user_edit)")


class MemoryDraftV2(_MemoryContentFields):
    """写入意图：**只有内容**，没有 id / root_id / version / 归属 / 时间戳。

    §6.2「Runtime replaces all identity fields with trusted request/session identity」
    在类型上的落地：id 与版本由存储层补齐，调用方**没有位置**去伪造它们。
    #1495 起也没有任何 scope / project 字段——写哪个文件由 kind/tier 决定。
    """

    @model_validator(mode="after")
    def _enforce(self) -> MemoryDraftV2:
        self._check_common_contract()
        return self


class MemoryRecordV2(_MemoryContentFields):
    """§6.1 的 durable memory envelope。

    字段顺序与 PRD 表格一致，便于逐行对账。`schema_version` 是字面量 2：
    这里不存在"未知版本也能解析"的宽松路径——未知版本必须 fail closed，
    否则 V3 的载荷会被 V2 的读者当成合法数据。
    """

    id: str = Field(min_length=1)
    schema_version: Literal[2] = SCHEMA_VERSION_V2
    root_id: str = Field(min_length=1)
    version: int = Field(ge=1)
    status: MemoryStatus = MemoryStatus.ACTIVE
    valid_at: str | None = None
    invalidated_at: str | None = None
    superseded_by: str | None = None
    created_at: str
    updated_at: str

    @model_validator(mode="after")
    def _enforce(self) -> MemoryRecordV2:
        self._check_common_contract()
        return self


class MemoryTombstoneV2(BaseModel):
    """Content-free view of a retained deletion tombstone (no owner routing)."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    id: str = Field(min_length=1)
    root_id: str = Field(min_length=1)
    status: Literal["deleted"] = "deleted"
    deleted_at: str = Field(min_length=1)


@dataclass(frozen=True, slots=True)
class MemorySettingsV2:
    """四个记忆开关（#1494 起持久化在 `memory-state/settings.json`）。

    定义放在叶子模块（types）而不是 store：settings owner 要读它，store 又要读
    settings owner——留在 store 会成环。store 仍 re-export 这个名字，既有导入不变。
    """

    extraction_enabled: bool = True
    recall_enabled: bool = True
    #: #1039 / PRD §5.3 第 4 条修订：主端点确定性 provider 类错误是否允许落一次备用。
    fallback_enabled: bool = True
    #: #1353 M6：`memory` 工具的写入是否需要人工审批（默认关 = 直接落盘）。
    write_approval: bool = False
