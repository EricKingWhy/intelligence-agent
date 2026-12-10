# ADR-0042 — Memory V2：类型化信封、版本化生命周期与派生索引

- **Status**: Accepted（V2 lifecycle 契约继续有效；生产 cutover 与 V1 退役状态见 ADR-0046）
- **Date**: 2026-09-23
- **Deciders**: 用户（PRD 契约逐条冻结，2026-09-22）+ 本 Agent（机制设计）
- **Related**:
  - Issue #297 / MEM-V2-1（父票 #296）
  - Issue #300 / MEM-V2-4（显式命令与治理 API）
  - `docs/PRD_PRODUCTION_LONG_TERM_MEMORY_V2.md`（下称 PRD；§4 产品模型、§6.1 信封、§6.6 持久化归属、§7 固定/有界/自由）
  - `docs/research/2026-09-22-production-long-term-memory-systems.md`
  - ADR-0008（Memory Capability 架构）、ADR-0009（多租户身份隔离 / 5 层 scope 枚举）、
    ADR-0024（Memory provider seam）、ADR-0026（硬删 + outbox 操作类型 + last-write-wins）、
    ADR-0031（`retrieve_memory` / `remember_this`）
- **Supersedes**: **无整体取代**。V1 的存储、数据与未迁移治理契约在 MEM-V2-7 前继续保留；
  #299/#300 明确登记的自动召回与显式命令切换属于本 ADR 的窄范围例外。
- **将于 MEM-V2-7 supersede 的旧决策**：§D10 逐条列出（这是 AC8 要求的显式登记）。
- **2026-09-26 状态更新**：MEM-V2-7 已批准生产 V2 独占接线；本分支已实现 cutover 工具，真实数据 reset 仍待执行。本 ADR 中关于 V1/V2 共存和 cutover 待办的描述是历史决策快照，当前决策由 [ADR-0046](0046-memory-v2-exclusive-runtime-and-clean-slate-cutover.md) 取代。
- **Refines**: ADR-0008 子决策 1（"scope 只实现 USER + SESSION"）——V2 新开
  `user_global` / `project` 两档，不改 V1 的 `USER` / `SESSION` 存储与授权语义。

**当前适用关系（2026-10-22，Issue #1490 / ADR-0056）**

- **继续适用**：D1（类型化信封 + fail-closed）；D6 的语义三分（当前移除/失效 ≠ 历史查看 ≠
  隐私删除）与墓碑防复活；D11 非目标；§3 的机制理由（除存储归属相关段落）。
- **决定级重开**：D2、D3、D4、D5、D6（仅"墓碑仍有效"以外的删除语义归属）、D7、D7.1、D8、
  D12 —— 逐条在对应决定下方标注被哪条裁决重开、新结论指向哪份后继规格。
- **随 owner 变更核对**：D9 的七方法与旧 provider/seam 指针、D10 的旧决策登记清单
  （见 D9/D10 下方标注），不得留下反向仍适用的指针。
- **Phase 历史不改写**：§5 的实测读数与 §5.1–§5.4 的审查轨迹原样保留，只作历史证据。
- **后继规格**：ADR-0056 §3（owner 表）、§7（处置索引）；施工落点 #1493、#1494、#1495、#1496。

---

## 1. Context

### 1.1 为什么现在做 V2

PRD 的出发点是三条已被观察到的缺陷，不是"想要更漂亮的 schema"：

| 缺陷 | 现状证据 | PRD 要求 |
| --- | --- | --- |
| 记录没有类型 | V1 `MemoryEntry` = generic `content + metadata`，语义全靠字符串 | §4.1 三种 kind，各自**固定字段**的 payload |
| scope 冒充长期记忆归属 | V1 只有 `USER` / `SESSION`；`SESSION` 被当成一个"档位" | §4.3 `user_global` / `project`；**SESSION 不是长期记忆的 scope** |
| 生命周期不可表达 | 覆盖写 + 硬删，没有版本历史，没有"失效但仍可读" | §5.4 / §6.1 version、superseded、invalidated |

### 1.2 与既有决策的冲突面（为什么需要一份新 ADR）

| 旧决策 | 冲突点 | 本票怎么处理 |
| --- | --- | --- |
| ADR-0009：5 层 `MemoryScope` 枚举，V1 只实现 `USER` + `SESSION` | V2 的合法值是 `user_global` / `project`，与 V1 集合**不重合** | 不复用同一枚举：V2 自带 `MemoryScope`（同名不同义，见 `memory/v2/types.py` 模块文档）。V1 枚举一个字节都不动 |
| ADR-0026 D4：「刻意不加 `updated_at` / `version`」 | V2 的核心不变量就是 `version` 单调 | 旧结论**的触发条件已成立**（它自己写了"将来若要按更新时间排序，那时再加列 + 迁移"）。但**加列这件事留给 MEM-V2-7**：V2 用**新表**承载，V1 表结构不动 |
| ADR-0026 D1：`update` = `upsert by id`；`forget` = 硬删无墓碑 | V2 的 `update` 派生新版本并保留历史；`invalidate` 保留内容 | V2 的 `update` / `invalidate` 是**新方法**，与 V1 的 `update` / `forget` 并存。硬删与墓碑归 MEM-V2-7 |
| ADR-0026 D3：outbox 的"脏 `operation` 按 upsert 自愈" | V2 outbox 是**新表**，可以带 `CHECK` 约束 | V2 outbox 装 `CHECK (operation IN ('upsert','delete'))`，不继承 D5 的"补列迁移"路径（新表没有老库形状） |
| ADR-0024 D1：provider 边界 = 整个 `MemoryComponents` 包 | 新增记忆操作面会不会变成"第二套 provider 体系"？ | **不冲突，且必须遵守**：V2 活在 `builtin` provider 内部；对外新增 `MemoryV2Capability` Protocol 只是 `builtin` 内部的端口，不新增 provider |
| ADR-0031：`retrieve_memory` / `remember_this` / `forget_memory` 原指向 V1 capability | V2 有新的操作面 | #299 将 `retrieve_memory` 接到 V2 recall；#300 将 `remember_this` / `forget_memory` 接到 V2 显式命令。工具名与统一执行路径保持不变；V1 数据及存储兼容路径的退场归 MEM-V2-7 |

### 1.3 为什么是 expand 而不是 cutover

用户当前有**真实记忆数据**在跑。ADR-0026 的硬删语义、V1 的 `USER`/`SESSION` 语义、
LangMem 的 run-end 写回全都在生产路径上。一次性切换会同时改动四件事（表结构、scope 语义、
生命周期语义、写回时机），任何一件出问题都不可归因。

⇒ 本票只交付**一条完整的 V2 通路**（create / read / update / invalidate / search），
V2 写入**不接** run-end 自动写回（即 V2 目前只有显式调用者），破坏性与切换归 MEM-V2-7。

---

## 2. Decision

### D1 — 信封 = 判别联合（kind × payload），全程 fail closed

`MemoryRecordV2` 的 `payload` 是 `Annotated[Semantic|Episodic|Procedural, Field(discriminator="kind")]`：

- 未识别的 `kind` 在**解析期**失败，不会落到任何分支；
- `kind` 字面量在信封与 payload 上各写一次，一致性由 after-validator 强制，不靠调用方自觉；
- 契约模型一律 `ConfigDict(extra="forbid", frozen=True)`——"模型输出里多带一个字段"不能静默变成合法记录；
- `schema_version` 是 `Literal[2]`：**未知版本必须 fail closed**，否则 V3 的载荷会被 V2 的读者当成合法数据。

### D2 — 内容字段与生命周期字段分离：`MemoryDraftV2` vs `MemoryRecordV2`

> **决定级重开（2026-10-22，Issue #1490）**：依据裁决 7（身份/scope 路由整体退役）与所有者
> 2026-10-19 转向决定。**被取代**：Store 从 trusted 上下文补 `tenant_id` / `user_id` 的**强制
> 身份填充**，以及由此产生的三元身份字段语义。**保留**：`id` / `root_id` / `version` /
> `operation` / `provenance` 等 Runtime 字段仍**禁止**由模型或调用方伪造；旧身份键只进只读
> 迁移档案与映射。**新结论指向**：ADR-0056 §3.1（内容 owner）、§3.7（history/provenance）；
> 施工落点 #1493（身份映射）、#1494（提交 seam）。

调用方提交的是 `MemoryDraftV2`——**只有内容**，没有 `id` / `root_id` / `version` /
`tenant_id` / `user_id` / 时间戳。这些字段由存储层从可信上下文补齐（PRD §6.2：
"Runtime replaces all identity fields with trusted request/session identity"）。

理由：校验规则（§4.1/§4.2/§4.3 的组合规则）必须在**写入前**就生效。如果只有完整信封做校验，
调用方就必须先瞎编一个 id/version/时间戳才能让记录过校验——那等于把服务器拥有的字段
变成调用方的输入。两半共用 `_MemoryContentFields`（含 `_check_common_contract`）。

### D3 — tier 与 scope 是两件事，各有硬规则

> **决定级重开（2026-10-22，Issue #1490）**：依据裁决 7。**被取代**：`scope ∈ {user_global,
> project}` 作为**归属路由**、`project_id` 作为授权维度，以及"profile 只允许 user_global"所依赖
> 的可见性集合划分。**保留**：`tier` 是访问层级不是第二份真相；`source_type` 与 provenance 的
> 对应关系（`user_edit` 是唯一允许空 provenance 的档位）继续适用。**新结论指向**：ADR-0056
> §3.7（provenance 归只读档案）；施工落点 #1493（旧 scope/project 键逐项映射）、#1495（去路由）。


- `tier ∈ {profile, collection}`（§4.2）：**访问层级，不是第二份真相**，两者共用同一批记录与生命周期。
- `profile` **只允许 `user_global` 的 `semantic`**（§4.2）。理由：profile 是"每次可自动注入的
  紧凑画像"，把 project 作用域的事实注入到所有会话就是越界。
- `scope ∈ {user_global, project}`；`project` 必须带 `project_id`，`user_global` 必须不带
  （两者互为反证，任一侧单独校验都能被绕过）。
- `source_type` 中 **`user_edit` 是唯一允许空 provenance 的档位**（§6.1 原文：`source_event_ids`
  "may be empty **only** for direct UI edits without a session"）。`automatic`（推断出来的）与
  `explicit_command`（会话里下的命令）都指得出事件，也必须指得出——空 provenance 的记忆
  无法被审计，也就无法被撤回。

### D4 — 身份只来自可信上下文；读写两侧的失败语义刻意不同

> **决定级重开（2026-10-22，Issue #1490）**：依据裁决 7。**被取代**：
> `TrustedMemoryIdentity(tenant_id, user_id, project_id)` 作为 Memory 读写路由三元组，以及
> "项目作用域写入核对 `record.project_id == trusted.project_id`"这条归属校验。**保留**：身份只
> 来自可信上下文、请求体身份一律不信；集合类"不可见 = 伪装成不存在"与写类"如实拒绝"的失败
> 语义分野（在内容提交 seam 上按 #1494 的合同重述）。**明确禁止**：把三元组换名 `owner_id`
> 复制成新路由。**新结论指向**：ADR-0056 §3.1/§3.7；施工落点 #1493、#1494、#1495。


`TrustedMemoryIdentity(tenant_id, user_id, project_id)` 由可信入口解析（请求上下文 / 会话绑定），
**请求体里的身份一律不信**（R1 末条）：

- 集合类方法（`get` / `list_versions`）：不可见 = **伪装成不存在**（`KeyError`）。
  区分"不存在"与"不是你的"等于把"别人的 id 是否存在"告诉调用方。
- 写类方法（`update` / `invalidate`）：**如实拒绝**（`PermissionError`）。
  入口层据此给 403 而不是 500。
- 项目作用域写入额外核对 `record.project_id == trusted.project_id`，不匹配抛
  `UntrustedIdentityError(PermissionError)`——**继承 `PermissionError` 是刻意的**，与 V1
  `SqliteMemoryRecordStore.delete` 的既有口径同源。

### D5 — 版本生命周期的不变量在数据库层，不在调用方纪律

> **决定级重开（2026-10-22，Issue #1490）**：依据裁决 1、2 与 16。**被取代**："版本生命周期
> 的不变量在 **SQLite** 层"这一实现落点（部分唯一索引 `memory_v2_one_active` 等）——内容权威
> 改为 Markdown（ADR-0056 §3.1），版本不变量改由单一提交 seam 保证。**保留**：`root_id` 稳定、
> `version` 单调、至多一条 active、版本号由存储层决定而非调用方给定、`update` 不允许改写归属。
> **新结论指向**：ADR-0056 §3.1；施工落点 #1494（单次提交），SQLite 侧退役归 #1496。


- 每条逻辑记忆有稳定 `root_id`，`version` 单调递增；
- **至多一条 active**，由 SQLite **部分唯一索引**强制：

  ```sql
  CREATE UNIQUE INDEX memory_v2_one_active
      ON memory_v2_records(root_id) WHERE status = 'active';
  ```

- `update` 在**同一事务**里先让出 root_id 上的 active 槽位（旧版置 `superseded` +
  记 `superseded_by`）再插入新版本；
- **版本号由存储层决定**（`previous.version + 1`），调用方给不了——R3 要求单调性是存储的
  保证，不是调用方的纪律；
- `update` **不允许改写 scope / project**：允许 draft 改写等于允许"把一条 user_global 记忆
  改成项目记忆"或反向——两者的可见性集合不同，那是越权而不是编辑；
- 并发写同一版本时，败者必然失败（先读到 active 已置 superseded → `_require_active` 抛
  `ValueError`；或撞上唯一索引 → 转成 `ValueError`），且败者事务整体回滚，
  胜者写下的 `superseded_by` 不会被改脏。两条路径都是 `ValueError`，所以结果不依赖调度顺序。

### D6 — `invalidate` 保留内容，不是删除

> **决定级重开（2026-10-22，Issue #1490）**：依据裁决 2（操作状态各自点名 owner）。**重开范围
> 仅限"墓碑仍有效"以外的删除语义归属**：`invalidate` / tombstone 的**存储归属**从 V2 SQLite
> 记录状态改为 ADR-0056 §3.5 的删除抑制事实（非可丢弃，带内容/来源哈希）。**保留**：语义三分
> （当前移除/失效 ≠ 历史查看 ≠ 隐私删除）、`invalidate` 保留内容不移出历史、墓碑拒绝旧输入
> 重放。**新结论指向**：ADR-0056 §3.5；施工落点 #1494。


`invalidate` 把 active 置为 `invalidated`，**保留内容与历史**（§5.4.2）。它只是把记录移出
active 检索面。V2 **没有硬删入口**——墓碑/删除 API 是 MEM-V2-7 的 Must Do，本票的 Must Not Do。

`MemoryStatus.DELETED` 作为 §6.1 tombstone 契约的**占位**存在，本票不产生它。

### D7 — SQLite 权威，Milvus 派生；索引失败永不回滚已提交事实

> **决定级重开（2026-10-22，Issue #1490）**：依据裁决 1、2、16。**被取代**："**SQLite 权威**"
> 这一标题句——当前内容权威是 Markdown（ADR-0056 §3.1）；`memory_v2_records` +
> `memory_v2_outbox` 双表作为内容与意图的落点随之退出。**保留**：Milvus 是**派生**索引、
> 索引失败永不回滚已提交事实；outbox "每个 id 一行 = 期望状态"、同 id 后写覆盖、自足路由列；
> `revision` 作为乐观令牌并重置重试预算；ack 失败与索引失败分开归因、死信预算只计索引侧失败。
> **裁决 16 的时序钉死**：`index.py` 与 outbox 合同存废由第 7 步单独裁，本票不动代码、不删文件。
> **新结论指向**：ADR-0056 §3.6（receipt）/§3.8（派生索引无事实所有权）；施工落点 #1494、
> #1496。


- 所有写方法都是"**记录行 + outbox 意图**同一 `BEGIN IMMEDIATE` 事务"。outbox 写失败时
  记录行不许单独存在（否则既查不到、也无法修复索引）。
- **新表**：`memory_v2_records` + `memory_v2_outbox`。不改造 V1 的
  `memory_records` / `memory_outbox`——就地改造会让"V2 写入"与"V1 读取"在同一列上语义分叉，
  而 #297 要求 V1 继续可运行。
- outbox 语义沿用 ADR-0026 D3 的结论（**每个 id 一行 = 索引期望状态**、同 id 后写覆盖前写、
  自足路由列），但**带 CHECK 约束**（见 §1.2 表）。
- `PendingMemoryChangeV2` 是**自足**的：删除变更没有"当前记录行"可依赖，relay 必须在记录行
  已改状态之后仍能正确删向量，所以路由列取 outbox 自己的值，JOIN 只用来取"要索引的内容"。
- `revision` 是乐观令牌：relay 同步的是哪个 revision，就只允许 ack 那个；
  **revision 变化同时重置重试预算**（新版本不是旧毒丸的证据）。
- `acknowledge` 失败与索引失败**分开归因**：前者意味着"我们连账都记不上"，后者意味着
  "外部索引不可用"，两者排障方向完全不同。
- **死信预算只统计索引侧失败**：连续 `MAX_CONSECUTIVE_FAILURES = 5` 次**索引**失败后进入
  本进程死信（不再空转，outbox 行保留可观察）。计数器活在进程内存里 ⇒ 重启自愈。
  `acknowledge` 失败**不**消耗该预算——它发生在索引**已经写成功之后**，把一次账本故障记成
  索引失败会让一条健康的 key 永久停摆（索引里有、outbox 行永远留着，两边静默分叉），
  而重试 ack 是幂等的、每轮只多一次 SQLite 写（不是忙等）。
- 账本故障走**独立**的升级路径：连续 `MAX_CONSECUTIVE_FAILURES` 次 ack 失败 ⇒ `logger.error`。
  只把它变可观察，**不**改变重试行为、**不**进死信。
- ⚠️ 这一条与 V1 刻意相反，属于需要登记的差异：V1 `memory/outbox_relay.py` 的 `flush` 把 ack
  失败也计入同一预算，理由写在它的注释里（"ack 持续失败的条目必须死信，不能靠每轮重复 upsert
  空转（毒丸）"）。V2 不采纳该取舍，因为 V2 的 outbox 行本身就是"未收敛"标记、且每轮最多一次
  幂等写；但 V1 真正担心的是"卡死且无人知晓"，这一点成立 ⇒ 用上面的独立 `ERROR` 升级补上。
  两条路径的记录契约不同（V1 `PendingMemory` / V2 `PendingMemoryChangeV2`），本票不改 V1。
  （2026-09-24 修后重审 Standards 轴提出，复核后确认采纳。）

### D8 — 检索命中必须回 SQLite 复核（AC7）

> **决定级重开（2026-10-22，Issue #1490）**：依据裁决 1、7。**被取代**："回 **SQLite** 复核"
> 与"归属必须落在调用方的可信身份（跨用户/跨项目/跨租户）"这一路由维度。**保留**：检索命中
> 必须回**权威源**复核（当前为 Markdown 内容权威），三重过滤的**语义**不变——记录必须存在、
> 状态必须可读（superseded/invalidated 不得命中）、归属必须落在可信上下文内。**新结论指向**：
> ADR-0056 §3.1；施工落点 #1495（读侧切换）。


`resolve_active_hits` 是检索路径上的**必经函数**，不是调用方的可选步骤。三重过滤缺一不可：

1. 记录在 SQLite 里必须**存在**（挡伪造 / 过期命中）；
2. 状态必须是 **active**（superseded / invalidated 不得被检索到 → AC5）；
3. 归属必须落在调用方的**可信身份**内（`store.get` 的授权语义 → 跨用户 / 跨项目 / 跨租户）。

理由：Milvus 是派生索引。少这一步，"索引里残留一条已失效 / 跨用户的向量"就等于
"把别人的内容注入本轮对话"。

### D9 — provider 边界沿用 ADR-0024，只在 `builtin` 内部新增端口

> **指针核对（2026-10-22，Issue #1490）**：D9 本身**不重开**。其"ADR-0024 D1 的 provider 边界
> 不变"一句指向的 ADR-0024 D1 已在 ADR-0024 的"当前适用关系"中标为历史；本条的**实质主张**
> （边界是 Protocol、Runtime 无 provider 专属分支、`search` 不顺手 flush）继续适用，只是边界的
> 落点从五件套改为 ADR-0056 §3.1 的单一提交 seam。见 ADR-0056 §7。

- 对外新增 `MemoryV2Capability` **Protocol**（7 方法：`create` / `update` / `invalidate` /
  `read` / `list_active` / `versions` / `search`）。这是 V2 的 provider-neutral 面：
  调用方（工具、API、后续 formation 流水线）只依赖这七个方法，不知道背后是 SQLite + Milvus
  还是别的实现。**边界是 Protocol，不是 `MemoryV2Service`**——后者只是当前唯一实现。
- **AgentRuntime 不新增任何 provider 专属分支**（Must Not Do）。
- `MemoryV2Service.search` 刻意**不**顺手 flush 索引：写路径与索引收敛是两件事，混在一起会让
  "检索一次"变成"写一次数据库"（并发下还会与 relay 抢锁）。这与 V1 既有语义一致。
- ADR-0024 D1 的 provider 边界（整个 `MemoryComponents` 包）**不变**：
  V2 是 `builtin` provider 内部的东西，`provider_name` 不因此改变。

### D10 — 将在 MEM-V2-7 被取代的旧决策（**AC8 的显式登记**）

> **指针核对（2026-10-22，Issue #1490）**：D10 的**表本身**不重开——它是"旧决策在 cutover 时
> 必须显式处置"的登记，仍然有效且正是本次重开的依据之一。**变化的是处置时点与责任票**：
> 裁决 16 把 C3 删除钉死在记忆转向**第 7 步**，裁决 7 把去路由拆成第 3/5/6 步，因此表中各项的
> 实际落点分别为 #1491（V1 退役）、#1493（身份映射）、#1495（读侧切换）、#1496（SQLite/索引
> 退役），不再由单一 MEM-V2-7 一次收口。**本票不预占任何一步**，只登记指针。

下表登记 V1 旧决策及其当前处理状态：未迁移的兼容路径在 MEM-V2-7 前继续适用；第 6 条的
工具接线已由 #299/#300 局部切换，自动召回安全边界见 D11。MEM-V2-7 必须**在票面上**显式
处理剩余旧路径（而不是"顺手改掉"）：

| # | 旧决策（锚点） | cutover 时的处置 | 为什么必须显式取代 |
| --- | --- | --- | --- |
| 1 | ADR-0009 子决策 2 + SESSION 隔离补充：V1 的 `MemoryScope` = `USER` / `SESSION`，SESSION 绑 `session_id` 做 namespace 隔离 | V2 的 `user_global` / `project` 取代它成为长期记忆归属；`session` 退出长期记忆 scope | 这不是"加两个枚举值"，是**归属语义的替换**：SESSION 的合法值被删除，`session_id` 从授权维度降级为 provenance（R6） |
| 2 | ADR-0026 D4：「刻意不加 `updated_at` / `version`」（附条件："将来若要按更新时间排序，那时再加列 + 迁移，并同步更新此结论"） | **条件已成立**。cutover 时为 V1 记录补版本，或用 V2 表承载后废弃 V1 表 | 旧 ADR 自己写明了触发条件与"同步更新此结论"的义务——本 ADR 即该结论的更新点，但**改动本身**归 MEM-V2-7 |
| 3 | ADR-0026 D1：`update` = `upsert by id`（同 id 覆盖，无历史） | 由 V2 的"派生新版本 + 旧版 superseded"取代 | 同一动词的**语义反转**（覆盖 vs 追加）。两条语义并存会让"更新了一条记忆"有两种可观察结果 |
| 4 | ADR-0026 D1 + Consequences ①：`forget` = **硬删无墓碑** | 引入 §6.1 的 tombstone 契约（`deleted` 状态 + 只留 hash）与最终删除 API | 用户当初选硬删是在"没有 tombstone 契约"的前提下做的；PRD §6.1 新增了该契约，取舍前提变了 |
| 5 | ADR-0026 D3 / D5：outbox 的"脏 `operation` 按 upsert 自愈"+ 就地 `ALTER TABLE` 补列迁移 | V2 outbox 有 `CHECK` 约束，不需要该兜底；cutover 后老库迁移路径退出 | 兜底是**无 CHECK 老库上的唯一防线**，它随老库一起退役。留着会让"未识别的 operation 值"在 V2 里也变成可接受输入 |
| 6 | ADR-0031 D2/D3/D6（§3 的工具契约面）：三个记忆工具原指向 V1 capability 与 `MemoryScope.USER` | #299 已将固定名称 `retrieve_memory` 接到 V2 recall；#300 已将 `remember_this` / `forget_memory` 接到 V2 显式命令；MEM-V2-7 负责最终淘汰剩余 V1 兼容路径 | 工具是对模型的**契约**，它们的 `description` 与环境行为必须与底层一致；并行期须明确每个工具当前指向，不能把整个切换误记为同一次 cutover |
| 7 | ADR-0008 子决策 1：V1 最小闭环（`update`/`delete` 留接口）+ 子决策 2 的三原语面（`store`/`recall`/`search`） | 由 V2 的七方法面取代 | ADR-0026 已部分 refines（动词纳入交付），但**面本身**（三原语 vs 七方法）到 cutover 才收敛 |
| 8 | ADR-0008 子决策 3/4 中"LangMem 通过 `BaseStore` 适配我们的存储" | LangMem 在 formation / consolidation 侧的去留，由 MEM-V2-2 决定后在此收口 | 本票**不动** LangMem（V2 尚未接自动写回）；此处登记是为了让 MEM-V2-7 不能以"没人提过"为由跳过 |

> **反向说明（本 ADR 明确不取代的）**：ADR-0024 的 provider 边界、ADR-0010 的
> CapabilityError 四码、ADR-0021 / ADR-0020b 的 Context Provider 消费模型，在 cutover 后**继续有效**。

### D11 — 非目标（明确排除）

- 不做跨 V1/V2 的 clean-slate cutover 与 legacy-path retirement（MEM-V2-7）。V2 记录的治理删除 API、内容清除、30 天内容无关 tombstone 与 outbox 删除由 #300 交付；它们不迁移或删除 V1 数据。
- 不做 Web UI（MEM-V2-5）。
- 不做后台模型抽取流水线（MEM-V2-2）。
- 不做最终召回排序 / 质量评估（MEM-V2-6）。
- 不引入 Graphiti 或图数据库。
- 不让 Milvus 成为事实源。
- 不激活 V2 的 run-end 自动写回。
- 不改 V1 schema、存储数据或授权语义，也不删任何真实记忆数据。#299 接入 V2 自动召回时，
  V1 自动召回不再向特权 `SystemMessage` 注入内容；V2 故障时也不回退到该路径。V1 显式工具的
  V2 切换由 #300 登记，剩余 V1 路径的最终退场归 MEM-V2-7。

### D12 — #300 增加 V2 治理生命周期，不提前 cutover

> **决定级重开（2026-10-22，Issue #1490）**：依据裁决 1、16。**被取代**："**SQLite 权威存储**"
> 与"索引删除失败由 outbox 重试"所依附的 SQLite outbox 落点；治理删除（内容清除、tombstone、
> 独立设置、显式命令）的**状态归属**改由 ADR-0056 §3.3/§3.4/§3.5 各自点名的 owner 承担。
> **保留**：失败不得恢复已删除内容、旧索引命中不得重新可读；不提前 cutover。**时序**：裁决 16
> 钉死 C3 删除与 ADR-0042 D7/D12/D7.1 重开同批在记忆转向第 7 步，本票只做决定级标注，不施工。
> **新结论指向**：ADR-0056 §3.3–§3.6；施工落点 #1494、#1496。


#300 在现有 V2 信封与 SQLite 权威存储上增加用户编辑、单条/批量删除、内容无关 tombstone、
独立设置和显式命令入口。索引仍是派生数据，SQLite 提交后的索引删除失败由 outbox 重试；
失败不得恢复已删除内容或让旧索引命中重新可读。此增量不改变 V1 schema、V1 fallback 或
#303 的 clean-slate cutover 责任。

---

## 3. Rationale

### 3.1 为什么用新表而不是扩 V1 的表

V1 的 `memory_records` 由 #156/#158/#159 冻结，`MemoryEntry`（generic content + metadata）
与 PRD §6.1 的信封形状不兼容：V1 没有 kind / payload / tier / scope / version / status /
provenance。就地改造会让"V2 写入"和"V1 读取"在同一列上语义分叉。

代价是短期双表并存；换来的是**两条路径各自完整**，cutover 才是一次干净的替换，
而不是一串"边改边跑"的高风险迁移。

### 3.2 为什么"至多一条 active"要交给数据库

应用层自觉在并发下必然失守（TOCTOU：先读状态再写）。这里其实是**两层**数据库约束，
各自接住不同的失败模式、各有独立的判别性测试——把它们混为一谈会得出过强的结论：

| 层 | 约束 | 接住什么 | 判别性测试 |
| --- | --- | --- | --- |
| 版本唯一 | 表级 `UNIQUE(root_id, version)` | 两个写者从**同一版本**派生、算出**同一个**目标版本 | `test_concurrent_updates_leave_exactly_one_active_version`（断言恰好一个成功、一个 `ValueError`、`list_active` 只剩胜者、`superseded_by` 未被败者改脏） |
| 至多一条 active | 部分唯一索引 `memory_v2_one_active`（`WHERE status='active'`） | **绕过 store** 的写入（原始 SQL / 其它写入方）插入"同 `root_id`、版本不同、两条都 active" | `test_at_most_one_active_is_enforced_by_the_partial_index_itself` |

⚠️ 2026-09-24 修后重审 Spec 轴指出：并发用例里两个写者的目标版本相同，**先**被表级
`UNIQUE(root_id, version)` 接住 ⇒ 它证明不了部分唯一索引在起作用。原始 SQL 探针复核成立
（`DROP INDEX memory_v2_one_active` 后那条非法插入会**成功**）。因此上表把两层分开登记，
并补了第二行那个用例；本轮变异红证里对应「把索引退化成非唯一 ⇒ 该用例变红」一条。

### 3.3 为什么 `MemoryDraftV2` 与 `MemoryRecordV2` 分成两个模型

见 D2。补充一条实测理由：如果只有一个模型，测试里为了构造"非法 draft"就必须先造一个
完整合法记录再改坏它——那会掩盖"非法输入在**写入前**就被拒绝"这件事，AC2 的
"without a partial SQLite or Milvus write" 就无从断言。

### 3.4 为什么 relay 不做成常驻 asyncio 任务

本票只交付**可调用的收敛原语**（`flush()`）。常驻任务属装配层生命周期（ADR-0024 D6
明确 `initialize()` / `close()` 归 provider），而 V2 目前没有装配进 `builtin` provider。
把它做成常驻任务会让"V2 尚未接线"变成"后台已经在跑"，与 Must Not Do 冲突。

---

## 4. Consequences

### 正面

- 记忆有了**可退役**的生命周期：`superseded` / `invalidated` 使"旧事实不再出现"与
  "旧事实仍可审计"同时成立（V1 的硬删做不到后者）。
- 检索面的安全性变成**可判定的**：`resolve_active_hits` 一个函数覆盖 AC5 + AC7，
  不依赖每条调用路径各自记得做授权。
- "至多一条 active"与"索引最终一致"都有**数据库层 / 事务层**的保障，不靠调用方纪律。
- V1 零改动 ⇒ 升级风险为 0，cutover 的爆炸半径被推迟到一个专门的票里处理。

### 负面 / 权衡

1. **双表并存期的认知成本**：仓库里同时有两套记忆模型、两套 `MemoryScope`（同名不同义）。
   缓解：两处模块文档互相指认，本 ADR 是集中锚点。这是 expand 阶段**必然**的代价。
2. **V2 目前没有自动写回**：只有显式调用者能写 V2。在 MEM-V2-2 之前，V2 通路是"通电但没接线"。
3. **`MemoryV2Service.search` 不 flush 索引** ⇒ 写入后短时间内检索仍可能看不到新记录
   （直到 relay 跑完一轮）。用户可见语义是"最终一致"，与 V1 一致（ADR-0026 代价④）。
4. **`PAYLOAD_FIELD_MAX_CHARS = 500` 是 PRD 未钉的收紧**：PRD 只钉了 `content` / `evidence`
   的上界。收紧（而非放宽）不违反 §6.1 的"不得弱化或替换固定字段"，但它是**本 ADR 引入的
   约束**——若后续票需要更长的 procedure 文本，改这里要同步改 PRD。
5. **重试计数活在进程内存**：重启会清空死信集合（这是**有意**的——重启后应当重试一次）。
   代价是无法跨进程对账"哪些 id 被判死"，只能靠 outbox 行 + 日志观察。

---

## 5. Implementation evidence

实现全部落在 `src/agent_harness/memory/v2/`（**新增目录**；V1 文件零改动）：

| 文件 | 承载的决策 |
| --- | --- |
| `types.py` | D1（判别联合 / `Literal[2]` / `extra="forbid"`）、D2（draft 与 record 共用 `_MemoryContentFields`）、D3（tier/scope/provenance 规则）、D4（`TrustedMemoryIdentity` / `UntrustedIdentityError` / `assert_trusted_identity`） |
| `store.py` | D5（版本 + **两层 active 约束**：表级 `UNIQUE(root_id, version)` + 部分唯一索引 + `_require_active` + scope/project 禁改）、D6（invalidate 保留内容）、D7（记录行 + outbox 同事务、`PendingMemoryChangeV2` 自足、`revision` ack） |
| `index.py` | D7（`MemoryV2VectorIndex` 端口、`MemoryV2IndexRelay` 的失败保留 / **索引侧**死信 / revision 重置、账本故障的独立 `ERROR` 升级）、D8（`resolve_active_hits`） |
| `capability.py` | D9（`MemoryV2Capability` Protocol + `MemoryV2Service` 组合） |
| `__init__.py` | 显式导出契约面（避免"包里任何东西都能被 `import *` 拿到"） |

测试（全部**新增**，`tests/memory/v2/`）：

| 文件 | 覆盖 |
| --- | --- |
| `_records.py` | 三种 payload 的工厂（含 `make_draft` / `make_record`），各测试文件共用 |
| `test_v2_types.py` | AC2 的边界与反控：内容/数值边界（含 `inf` / `-inf` / `nan`）、kind-payload 判别、tier/scope 组合、provenance（豁免面 = `user_edit` **且** 无会话；带会话的 `user_edit` 仍须指得出事件）、身份冲突、不可变性 |
| `test_v2_store.py` | AC1（roundtrip）、AC3（跨会话项目可见性 + 跨项目/用户/租户不可见）、AC4（版本 + supersession + 版本历史）、AC5（失效不出 active 面）、AC6 前半（outbox 入队 / ack revision / 自足路由）、**并发 active 不变量**（+ 部分唯一索引的独立判别性用例）、`list_active` 的 project 谓词判别性（含**三个越权方向**）、`get` 的项目归属判别性、`profile` 存档往返 |
| `test_v2_index.py` | AC6（注入 upsert **与 delete** 失败 ⇒ 已提交事实保留 + outbox 可恢复 + 重放恰好收敛一次）、死信预算与 revision 重置、账本故障不消耗索引预算、账本持续失败的 `ERROR` 升级、AC7（伪造/过期/跨归属命中复核） |
| `test_v2_capability.py` | 经 `MemoryV2Capability` Protocol 走完整生命周期（create → search → update → invalidate）+ 实现与 Protocol 的方法面一致性 |

### 5.1 实测读数（本机，2026-09-24；处置完两轮审查 findings 之后重测）

**断言口径：用例数与失败集合（可复现）；耗时只作参考，不作断言**（2026-09-24 修后重审 Spec 轴 P4-1）。

```
$ .venv/Scripts/python.exe -m pytest tests/memory/v2 -q --no-header
119 passed

$ .venv/Scripts/python.exe -m ruff check .
All checks passed!

$ .venv/Scripts/python.exe -m pytest tests/memory -q --no-header     # 全量 = V1 225 + V2 119
失败集合 = { tests/memory/test_memory_lifecycle.py
             ::test_concurrent_writers_converge_on_one_row_and_one_index_state }
形态恒为 sqlite3.OperationalError: attempt to write a readonly database
（V1 既存环境 flaky，见 §5.2）—— **除它之外无任何失败**。
```

> ⚠ **本节的证据外延在 2026-09-24 被两轴审查驳回并已更正两次**：
>
> 1. 首轮修复前本节写的是"102 条全绿 + `-k concurrent` 连跑 10 次 10/10 ⇒ V2 不受该环境
>    通道影响"。后半个推论不成立（理由见 §5.2 末尾的"结论边界"）⇒ 本节改为只声明**观测**。
> 2. 修后重审后又把口径从"`338 passed` / 秒数"改成**失败集合**：本机负载下总数与秒数都
>    不可复现，用它们当断言等于给自己埋一条假红灯。
>
> 现在本节声明的是：**在本次运行里，V2 的 119 条全绿、全量只有 §5.2 登记的那一条失败**。

### 5.2 全量套件里那条 V1 失败：判定为**既存 flaky，非本票回归**

`tests/memory/test_memory_lifecycle.py::test_concurrent_writers_converge_on_one_row_and_one_index_state`
报 `sqlite3.OperationalError: attempt to write a readonly database`。

调查过程一度出现"看起来是我的 import 触发的"假象，因此把**全部读数与排除步骤**都留在这里
（这是一节方法论记录：小样本上的相关性会骗人）。

| # | 树 | 命令 | 结果 |
| --- | --- | --- | --- |
| 1 | 工作树（含 V2） | `pytest tests/memory` | 327 tests, **1 failed** |
| 2 | 工作树 | 同上，重复 3 次 | 327, **1 failed**（3/3：同一用例、同一 `index=125`、同一错误） |
| 3 | 工作树 | `pytest tests/memory --ignore=tests/memory/v2` | 225, **0 failed** |
| 4 | **纯净基线树**（`git archive HEAD`，无 V2 代码） | `pytest tests/memory` | 225, **0 failed**（第 1 次） |
| 5 | 工作树 | `--ignore=tests/memory/v2 -p json` | 225, **1 failed** ← 与 V2 无关的扰动也让它变红 |
| 6 | 工作树 | `--ignore=tests/memory/v2 -p agent_harness.memory.v2.types` | 225, **1 failed** |
| 7 | **纯净基线树** | `pytest tests/memory`（plain 复跑） | 225, **1 failed** ← **决定性：没有 V2 也会红** |
| 8 | **纯净基线树** | `pytest tests/memory -p json` | 225, **1 failed**（同一用例、同一 index） |

排除步骤（按发生顺序）：

1. **执行顺序**：junitxml 中该用例是第 **125** 条，第一条 V2 用例是第 **225** 条
   ⇒ 失败发生时**没有任何 V2 测试执行过**，排除"V2 测试改了共享状态"。
2. **基线 A/B**：`git archive HEAD` 取纯净树。两项正控：该树确认**不含**
   `src/agent_harness/memory/v2` 与 `tests/memory/v2`；且实测 `agent_harness` 确实从基线树导入
   （`PYTHONPATH` 生效）——否则就是"拿文件跟它自己比"。
3. **初步推断（后被证伪）**：`--ignore=tests/memory/v2` 只去掉 V2 **用例**，V2 **源码**仍在树里
   ⇒ 0 failed。当时据此推断"触发通道 = 收集期 import 了 V2 包"。
4. **自我证伪**：`-p json`（stdlib、no-op 插件，与 V2 毫无关系）同样让该用例变红
   ⇒ 触发器不是 V2 的 import，而是"进程受到轻微扰动"这件事本身。
5. **闭合**：纯净基线树 plain 复跑 **1 failed**（第 7 行）。基线在无 V2 时同样复现 ⇒ 结论成立。

**结论**：该用例在**本机沙箱**里 flaky，形态恒为 `attempt to write a readonly database`，
与 V1 无关，也**不是本票引入的回归**（第 7 行是决定性读数：无 V2 的纯净树上同样复现）。
频率**没有可信估计**（基线 2 次里红 1 次，样本太小）；也不能排除"测试越多越容易触发"，
但那属**负载/环境**通道。
可疑诱因（**未验证，仅列方向**）：SQLite 的 WAL/journal 与沙箱文件保护守卫在
`%TEMP%` 下的竞争——本仓 `safe-delete` 守卫的告警实测就指向
`pytest-of-…/garbage-<uuid>`，说明该目录处在守卫视野内。

#### 结论边界：本节证不了"V2 免疫该通道"（2026-09-24 两轴 Standards 轴指出，复核后确认成立）

上面每一行证明的都是"**这条 V1 用例**在无 V2 的树上同样红"。它**不**支持下面这个外推：

> 本票新增的并发用例用的是**同一种落盘方式**（`tmp_path` ⇒ 同一 `%TEMP%` 下方 + 每操作
> 新连接 + `BEGIN IMMEDIATE`）。同一通道若打中它，暴露出来的症状**不是** `OperationalError`，
> 而是"败者抛出的异常类型不等于 `ValueError`"（该用例断言败者必为 `ValueError`）
> ⇒ 表现为**本票自己的红**，与 V1 那条一样不可归因。

因此：

- "V2 的 114 条本次全绿"只能读作**本次运行未被触发**（观测），不能读作**V2 免疫**（性质）；
- 本票的并发用例只能作为"在未被环境干扰的运行里 R3/R4 成立"的证据，**不能**作为
  "V2 并发安全性已被稳定验证"的证据；
- 该非确定性是**施工环境**问题（`%TEMP%` 落在 `safe-delete` 守卫视野内），处置归环境/工具线，
  **不改变本票的实现结论**。

处置口径：按 Scope Lock（AGENTS.md §8）本票**只报告、不顺手修**；该 flaky 的修复归属 V1 记忆线。
备选方向：让并发写者各自用独立 DB 文件，或把该用例的并发写串行化。
**不允许**用放宽断言 / 缩小范围的方式让它变绿。

---

### 5.3 本轮审查 findings 的处置与变异红证（2026-09-24）

两轴独立审查（Standards + Spec，各一只读子代理，fixed point `7dc5eb4`）判 `NEEDS-FIX`：
`P0=0`；两轴独立收敛到**同一个 P1**。逐条处置如下。

判别性口径（2026-09-24 修后重审 Standards 轴 P3-3 要求收敛）：**凡能用「回退实现 ⇒ 目标用例变红」
证明的，下文给出红在哪条**；结构性删除与文档更正没有变异红证，它们的判别性来源在下文单独说明
（把"删死代码"写成"回退即变红"是过强的声明）。同一处修复内部**互为冗余**的两半，只回退其中一半
**应当仍然绿**——`首轮 P2` 那一行即属此类，已按该口径改写。

| # | finding | 处置 | 红证（回退 ⇒ 红在哪条） |
| --- | --- | --- | --- |
| **P1** | `list_active` 的项目谓词写成"调用方有 `project_id` 就按 `project_id` 比较" ⇒ `user_global` 行（`project_id` 为 `NULL`）被**静默**筛掉，破坏 §4.3 / R5。两轴独立复现。 | 谓词改为 `AND (scope <> 'project' OR project_id = ?)`——项目过滤**只**对 `project` 作用域生效 | 回退谓词 ⇒ `test_list_active_user_global_is_visible_with_a_project_context` 红 |
| **P2** | AC6 / R7 的 **delete 失败**半边无判别性测试（`fail_delete` 零引用） | 新增 `test_index_delete_failure_keeps_the_committed_state_and_the_intent`（失败保留状态与意图 + 恢复后恰好在 `delete_calls` 里出现一次），并给 AC5 用例补 `contains` / `delete_calls` 断言（原断言只看 `search` 结果，query 不匹配也同样为空） | 回退需改实现（本仓库不改生产代码来造红证）；该用例同时钉住"失败路径不得假装成功" |
| **P2** | `acknowledge` 失败与索引失败**共用**重试预算 ⇒ 一次账本故障可永久毒住一条健康的 key | 拆开：`_apply` 成功即清预算；ack 失败只记日志、**不**消耗预算（`MemoryV2IndexRelay` docstring 同步） | 整段结构回退（= 修复前）⇒ `test_acknowledge_failure_does_not_poison_the_index_retry_budget` 红。<br>⚠️ 只回退其中**一半**（把 ack 改回共用预算、但保留"索引成功即清预算"）**仍然绿**——两处互为冗余，索引每轮成功都会清掉共享计数，毒丸攒不到上限。变异脚本把这一条按 `expect=green` 登记，不再写成"回退即红" |
| **P3** | 死信预算与 revision 重置无测试 | 新增两条：预算耗尽后**不再尝试**但 outbox 行保留；同 id 的 revision 变化重置预算 | 回退死信判断 ⇒ 预算用例红 |
| **P3** | `explicit_command` 允许空 provenance（§6.1 的豁免面只有 `user_edit`） | 收紧为"`user_edit` 是唯一豁免档"。（修后重审又进一步收紧为**合取**——`user_edit` **且**无会话——见 §5.4 第 7 条） | 回退成只拦 `automatic` ⇒ `test_provenance_sources_reject_empty_source_event_ids[explicit_command]` 红 |
| **P3** | `tier = profile` 未经存储层往返验证 | 新增 `test_profile_tier_roundtrips_through_the_store` | 回退 `_values` 的 tier 为常量 ⇒ 该用例红 |
| **P3** | `allow_inf_nan=False` 冗余（`ge`/`le` 已挡住非有限值） | 删掉该参数，并补 `inf` / `-inf` 反控（`nan` 原本已有） | 该断言由 `ge`/`le` 提供；见 `test_importance_out_of_range_rejected` / `..._strength_...` |
| **P3** | 死代码：`MemoryV2Service.store` property、`MemoryV2IndexRelay.stop()`、`indexed` 列（只写不读）、4 个包级导出常量零消费者、`MemoryV2Capability` 未导出 | 全部删除；改为在 `__init__.py` 导出 `MemoryV2Capability`（D9 说"边界是 Protocol"，导出它才与之一致） | 结构性删除，无红证（见下"为何这几条没有变异"） |
| **P3** | ADR-0031 的决策号误引（D8 实为 `tool_scope`，与 capability/USER 无关） | §D10 第 6 行改为 `D2/D3/D6`（D6 正是"描述与底层不一致"的既有实例） | 文档更正 |
| **P3** | 本 ADR 自述的"需被 PRD / PHASE_STATUS 引用"义务未履行（`grep 0042` 零命中） | 在 `docs/PHASE_STATUS.md` 的 Memory V2 条目下加指针 | 文档更正 |

**为什么"删死代码"这几条没有变异红证**：删除件的判别性由**编译/导入期**承担——
`MemoryV2Service.store` 与 `MemoryV2IndexRelay.stop` 一旦被删，任何残留引用会直接
`AttributeError`；`indexed` 列的删除会让 `acknowledge` 少一次写，而该写没有任何读者
（`grep -rn indexed src/agent_harness/memory/v2/ tests/memory/v2/` 零命中）。
为这类删除造"回退 ⇒ 变红"是把可编译性当测试，收益为负。

变异红证脚本（`.scratch/mutation_proof_297.py`，非交付物）：每条用例带 `expect` 字段声明判别性
（`red` = 回退后**必须**变红；`green` = 冗余半边，回退后**应当**仍绿），脚本逐条核对。
它不依赖任何 git 写操作——只读写目标源文件的字节，`finally` 里按原始字节恢复并逐字节比对；
另外启动时把被触碰的文件副本放到 `.scratch/mutation_backup/`（脚本被硬杀时手工还原用）。
读数见 §5.4。

---

### 5.4 修后重审 findings 的处置（2026-09-24）

按 `docs/SDD_WORKFLOW_PROTOCOL.md` §8.3 第 4 条，修后用掉**每轴 1 轮**重审预算：两个只读子代理
分别从 Standards / Spec 轴审 `7dc5eb4..16d12d7`，**均判 `PASS-WITH-NITS`（`P0=0`、`P1=0`）**。
逐条处置如下（这些是**修后重审**提出的新 findings，与 §5.3 的首轮 findings 不同批）。

| # | 轴 / 编号 | finding | 处置 | 判别性证据 |
| --- | --- | --- | --- | --- |
| 1 | Standards P2-1 | ADR §D7 把"连续失败后死信"写得像对**所有**失败都成立，与代码（只统计索引侧）不符 | §D7 改写为"死信预算**只**统计索引侧失败"，并补账本故障的独立 `ERROR` 升级 | 文档与实现一致；实现侧由第 4 条的红证覆盖 |
| 2 | Standards P2-2 | ack 无界重试且**无升级**，与 V1 `outbox_relay.py` 的刻意相反策略冲突 | 采纳"独立升级"：新增 `_count_ack_failure`，连续 `MAX_CONSECUTIVE_FAILURES` 次 ack 失败 ⇒ `logger.error`（仍不死信）；§D7 明确登记与 V1 的差异及理由 | 新增 `test_a_persistently_failing_ledger_escalates_to_error_without_dead_lettering`；变异「删掉 ERROR 升级」⇒ 该用例红 |
| 3 | Standards P3-1 | `index.py` 模块 docstring 声称两边"策略一致"，在 ack 预算这一点上已为假 | 改写为"共有的策略 + **一处刻意不跟 V1** 的地方"，指到 V1 文件与 §D7 | 文档更正 |
| 4 | Standards P3-2 | §5.3 末尾悬挂了本属 §5.2 的收尾段（Scope Lock 措辞） | 移回 §5.2 末尾，§5.3 只留本轮内容 | 文档更正 |
| 5 | Standards P3-3 / Spec P4-2 | 变异脚本标签/判别性声明过强（把冗余半边写成"回退即红"） | 脚本引入 `expect` 字段（`red`/`green`）并对冗余半边按 `green` 登记；§5.3 的 P2 行同步改写；§5.3 表头口径改写 | 脚本自检：冗余半边登记为 `green` 且实测 `rc=0` |
| 6 | Standards P3-4 / Spec P3-2 | P1 的原理在 ADR 内多处复述；§5.3 表头"每条都用回退⇒变红"与其中两行（delete 失败、删死代码）矛盾 | §5.3 表头按"给了红证 / 未给红证"分口径重写（见第 5 条）；P1 原理的单点解释留在 `SqliteMemoryV2Store.list_active` 的 docstring，本 ADR 只留指向该用例的指针 | 文档更正 |
| 7 | Standards P4-1 / Spec P2-3 | provenance 豁免只看 `source_type`，忽略 `source_session_id` ⇒ 带会话的 `user_edit` 也能空 provenance，宽于 §6.1 | 收紧为**合取**：`user_edit` **且** `source_session_id is None` 才豁免 | 新增 `test_user_edit_with_a_session_still_requires_an_event_id`；变异「豁免只判 `source_type`」⇒ 该用例红 |
| 8 | Spec P2-1 | `list_active` 的越权方向（跨项目 / 跨租户 / 同租户他人）无判别性测试——把谓词整段删掉，V2 用例仍全绿 | 新增 `test_list_active_project_scope_never_leaks_across_projects_or_identities`（三个方向的邻居同场） | 变异「项目谓词整段删掉」⇒ 该用例红 |
| 9 | Spec P2-2 | ADR §3.2 把"部分唯一索引"的判别性挂在一个实际由表级 `UNIQUE(root_id, version)` 接住的用例上 | §3.2 改为**两层约束分表**登记；补 `test_at_most_one_active_is_enforced_by_the_partial_index_itself`（原始 SQL 绕过 store 插两条 active、版本不同） | 变异「`memory_v2_one_active` 退化成非唯一」⇒ 该用例红（探针复核：`DROP INDEX` 后非法插入**成功**） |
| 10 | Spec P3-1 | `get` 的"project 记录 + 无项目上下文"只被间接覆盖 | 新增 `test_get_of_a_project_record_is_denied_without_a_project_context`（同用户、无项目上下文 ⇒ `KeyError`） | 变异「`_visible` 删掉项目归属判断」⇒ 该用例红 |
| 11 | Spec P3-3 | AC8 的"V1 套件保持 green"在本机不字面成立 | 已在 §5.2 登记为**既存环境性 flaky**（非本票回归），并在 §7 门禁条款里写明只允许那一条 | §5.2 的对照证据链 |
| 12 | Spec P4-1 | §5.1 的耗时读数为秒级、不可复现 | §5.4 起改为登记**用例数 / 失败集合**（可复现），耗时只作参考不再作为断言 | 见下方重测读数 |
| 13 | Standards P4-2 | 变异脚本被硬中断会留脏工作树 | 脚本启动时把被触碰文件备份到 `.scratch/mutation_backup/`，并在输出里打印还原路径 | 脚本自证 |

**§5.4 重测读数（本机，2026-09-24，口径 = 用例数与失败集合）**：

- `pytest tests/memory/v2` = **119 passed**（由 114 → +5：§5.3 与本节的 5 条新用例）；
- `ruff check .` = `All checks passed!`；
- `pytest tests/memory`（含 V1）实测 **344 tests / 1 failed**，失败集合恰好是
  **{ `tests/memory/test_memory_lifecycle.py::test_concurrent_writers_converge_on_one_row_and_one_index_state` }**
  = §5.2 登记的那一条 V1 环境性失败，**集合差集为空**、无新增失败
  （判定口径见 §5.1/§5.2：看集合，不看失败数）；
- 变异脚本 `.scratch/mutation_proof_297.py`：**12 条**用例全部按各自的 `expect` 落地
  （11 条 `red` 实测变红 + 1 条 `green` 实测仍绿，后者正是 §5.3 首轮 P2 那对冗余半边）。

---

## 6. License / 上游复用

本票**没有实质复制或移植任何上游代码**：`memory/v2/**` 是依据 PRD 与本仓既有模式
（"每操作新连接 + `busy_timeout`"、outbox 的"每个 id 一行 = 期望状态"）新写的。
`memory/v2/store.py` 的 `_connect` 模式与 V1 `memory/sqlite_record_store.py` 同款，
但两者同属本仓库（同一 LICENSE），不构成第三方来源。

⇒ 无需新增第三方 license notice。若后续票（MEM-V2-2 的 formation）实质移植上游
LangMem / 其他项目的代码，**该票**必须补 license notice——本 ADR 在此登记该义务。

---

## 7. 验证与登记约定

- **门禁**：`ruff check .`（gate0 的 `ruff` 车道）必须 clean；`pytest tests/memory/v2` 必须全绿
  （本机 119/119）；`pytest tests/memory`（含 V1）的**失败集合**只允许是 §5.2 登记的那一条 V1
  环境性失败（形态恒为 `attempt to write a readonly database`）。判据是**集合差集为空**，
  不是"失败数"——本机负载下总数不可复现（§5.1）。任何**新增**失败一律按本票回归处理。
  判别性证据见 §5.3 与 §5.4（两轮 findings 的逐条变异红证；脚本 `.scratch/mutation_proof_297.py`
  的 `expect` 字段就是逐条的判别性声明）。
- **覆盖**：本票的 commit 必须在 `docs/review_ledger.d/` 有归属行（`scripts/check_review_coverage.py`）。
- **ADR 索引**：本 ADR 已在 `docs/PHASE_STATUS.md` 的 Memory V2 条目下被引用（2026-09-24 补），
  否则后续票找不到它。

### D7.1 - explicit recovery after total derived-index loss (2026-09-30)

> **决定级重开（2026-10-22，Issue #1490）**：依据裁决 16。**被取代**：本决定的前提
> "SQLite remains the sole rebuild source" 与操作命令 `scripts/rebuild_memory_v2_index.py` 的
> 存在——该脚本已不在仓库中（ADR-0056 §3.8 登记了该缺口），且重建源改为 Markdown 内容权威。
> **保留**：派生索引全损后可显式恢复、恢复只重放 `active` 记录、经 outbox 收敛而不直写 Milvus、
> 栅栏与锁的运维纪律。**施工归属**：裁决 16 钉死与 C3 删除同批在记忆转向**第 7 步**；本票不
> 重建该脚本、不删文件。**新结论指向**：ADR-0056 §3.8；施工落点 #1496。
> **#1496 落定（2026-12-07）**：重建入口（`scripts/rebuild_memory_v2_index.py` /
> `MemoryV2IndexRelay.rebuild_from_authority` / `SqliteMemoryV2Store.enqueue_active_index_rebuild`）
> 已删除，不重建。正文（下方英文）为历史快照，当前无运维命令。


SQLite remains the sole rebuild source. The operator command `scripts/rebuild_memory_v2_index.py`
rebuilds only active V2 records from the existing `<workspace_dir>/memory-v2.db`; it does not
rebuild legacy V1 records in `memory.db`. It requires an existing V2 database/schema, takes the
workspace `InstanceLock`, refuses `ALLOW_SHARED_ROOT`, and publishes the separate
`.memory-v2-index-rebuild-in-progress` fence before checking active shared-root writer leases.
The JSON is written and synced to a same-directory temporary file before atomic publication;
a retry recovers the narrow interruption window after publication. Normal startup and late
`ALLOW_SHARED_ROOT` registration both refuse that fence. A failed run retains it so the operator
can stop the writer and retry; only a successful drained rebuild clears it while holding the
workspace lock. This fence is root-local and only understood by the current code: operators must
stop every writer that can target the same Milvus collection from any workspace root, clone, or
host, including old builds and auto-restarting services, before running the command. It is
separate from the destructive clean-slate cutover fence. The command has no
collection argument: it uses the application's configured Memory collection and rejects an exact
alias of the separate Knowledge collection. It never drops or clears a collection.

The store atomically requeues each current `active` record as an outbox UPSERT using only its
trusted routing fields; the existing relay and stable-ID Milvus adapter perform the writes.
Existing DELETE intents remain authoritative for inactive records. Repeating the command
converges by upsert, while a failed relay leaves durable outbox work and returns a non-zero
process status. Tests use a fake index; no live collection is accessed as part of this decision.

#### 方案依据（REUSE / ADAPT / BUILD）

- **REUSE — existing SQLite outbox and relay.** AWS Prescriptive Guidance describes the
  transactional-outbox pattern as keeping authoritative state and delivery intent together,
  and explicitly warns that consumers must be idempotent because delivery can duplicate.
  Rebuild therefore requeues active SQLite records through `memory_v2_outbox` and uses the
  existing relay; it does not add a second direct-to-Milvus writer. This preserves SQLite
  authority and the single Provider/Adapter boundary in `AGENTS.md` §7. Local source proof at
  read commit `8daf6b62788cf0569fa7d5aafb7dc2ed4046ea8f`: `src/agent_harness/memory/v2/store.py:739-768`
  atomically requeues active routing rows; `src/agent_harness/memory/v2/index.py:159-168`
  drains the existing relay and fails if work remains.
- **ADAPT — Milvus upsert for replay.** Milvus documents upsert as insert when the primary key
  is absent and update when it exists. The V2 adapter derives a stable key from tenant, user,
  scope, project route, and record ID, so retries converge without clearing or recreating the
  shared collection. This preserves V1 data and the separate Knowledge collection. Local source
  proof at the same read commit: `src/agent_harness/memory/v2/milvus_index.py:27-48` hashes the
  stable routing identity and calls the existing adapter's `upsert` operation.
- **BOUNDARY — consistency and operator coordination.** Milvus documents four consistency
  levels and defaults to bounded staleness; V2 search explicitly requests `Strong` in
  `src/agent_harness/memory/v2/milvus_index.py:91` (read commit
  `8daf6b62788cf0569fa7d5aafb7dc2ed4046ea8f`). A successful command means all SQLite outbox
  work drained through the adapter; collection writers outside this workspace still must be
  stopped because the local `InstanceLock` cannot fence another clone or host.
- **BUILD — operator entry point and local fence.** At baseline
  `2c2e7b481828f4d638865fd2c2664257baa6ca1d`, `git ls-tree -r --name-only 2c2e7b481828f4d638865fd2c2664257baa6ca1d -- scripts | rg -i 'rebuild|reindex|memory.*index'`
  returned no matching script. A matching
  `git grep -n -i -E '(rebuild|reindex).*(memory|milvus)|(memory|milvus).*(rebuild|reindex)' 2c2e7b481828f4d638865fd2c2664257baa6ca1d -- scripts/ src/agent_harness/memory/v2/`
  found only `src/agent_harness/memory/v2/runner.py:604`, which rebuilds a run slice rather
  than the vector index. The V2 index-rebuild operator entry point and local fence are therefore new;
  persistence, retries, and index writes reuse the existing implementation. No upstream code is
  copied or ported, so no third-party code license is introduced.

Sources checked 2026-09-30:

1. AWS Prescriptive Guidance, [Transactional outbox pattern](https://docs.aws.amazon.com/prescriptive-guidance/latest/cloud-design-patterns/transactional-outbox.html) — atomic delivery intent and idempotent consumers.
2. Milvus, [Upsert Entities](https://milvus.io/docs/upsert-entities.md) — primary-key insert/update semantics used for retry convergence.
3. Milvus, [Consistency](https://milvus.io/docs/consistency.md) — read-visibility levels and the bounded-staleness default.
4. SQLite, [Online Backup API](https://www.sqlite.org/backup.html) — a consistent snapshot alternative; this command instead requires writers to be stopped and reads the authoritative database directly.

These sources are listed for future design work in `docs/agents/reference-sources.md` §2 Memory.
