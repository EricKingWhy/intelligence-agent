/** Shared types — mirror backend SessionEvent / AgentEvent shapes.
 * Source of truth: src/agent_harness/agent/types.py + session/event.py
 * Frontend never owns truth; it projects events into view-models.
 */

/**
 * Event type constants are GENERATED from session/event.py (single source) —
 * see web/src/generated/event-types.ts. Do not hand-edit values here.
 */
export { EventType, STREAM_ONLY_TYPES, type EventTypeValue } from './generated/event-types';

import type { ImageAttachmentRef } from './lib/attachmentRefs';
import type { ErrorShape } from './lib/toolShapes';

/** A single SSE frame from POST /api/sessions or durable event from GET events. */
export interface AgentEvent {
  type: string;
  data: Record<string, unknown>;
  seq: number | null;
  /** ⚠ 可能整个键缺失，但**只在历史事件路径**：`GET /api/sessions/<id>/events` 走
   *  `SessionEvent.to_dict`，它省略值为 None 的字段（实测 59 事件里 2 条无此键：
   *  session/started、user/message）。**SSE 帧相反**——`web/serialization.py::_envelope`
   *  恒写这个键，无归属显式下发 `null`（实测 59/59 帧键都在）。两条路径喂同一个
   *  `AgentEvent`，故类型取超集「可能缺失」；契约与冻结规格一致
   *  （03_SESSION_EVENT_MODEL.md 的 `run_id?` / 03_RUNTIME_EVENT_CONTRACT.md 的
   *  `run_id?: string | null`）。判空一律宽松 `!= null`：严格 `!== null` 会把键缺失
   *  当有值，run_id 直接 `.slice()` 抛 TypeError。 */
  run_id?: string | null;
  /** 语义与超集理由同 `run_id`。⚠ 额外陷阱：模板字符串接受 `undefined`，所以
   *  `if (e.step_id !== null) \`step ${e.step_id}\`` 仍能通过 tsc——**正是 BUG-008
   *  的写法**（渲染出字面量 "step undefined" 与伪造 key `step:undefined`）。
   *  本字段必须 `!= null` 判空。 */
  step_id?: number | null;
  /** Durable-event timestamp (SessionEvent.time, present on GET /events history).
   *  SSE frames don't carry it yet — projection falls back to client clock. */
  time?: string;
  /** Present on historical events read from the store. */
  event_id?: string;
  /** Present on SSE-streamed events (injected by POST /api/sessions endpoint).
   *  Absent on historical events read from the store (session_id is known from the URL). */
  session_id?: string;
  /** Reasoning 块聚合键——envelope 顶层字段（T-contract #116，后端 SessionEvent.block_id
   *  序列化位置）。reasoning/started|delta|completed|interrupted 携带；data.block_id
   *  是 legacy 容错位（投影解析顺序：envelope → data → 合成）。 */
  block_id?: string;
}

/** 项目引用（WS-3 / #153；后端 `src/agent_harness/web/app.py::WorkspaceRef`）。
 *  `id` 用于请求与重命名，`title` 用于显示——两者都由后端给，前端零推导。 */
export interface WorkspaceRef {
  id: string;
  title: string;
}

/** 项目目录状态（WS-4 / #154，后端 `web/projects.py::Project.status`）。
 *  `missing-dir` = 注册时存在、现在被移走/改名——后端**只如实上报，不改记录**，
 *  所以前端也不能据此隐藏项目（那会把用户注册过的东西变没）。 */
export type ProjectStatus = 'ok' | 'missing-dir';

/** 项目实体（WS-4 / #154，后端 `web/projects.py::Project`）。
 *
 *  `session_ids` 是**账本手工序**（用户拖出来的顺序，后端已过滤成员资格）——
 *  前端按它渲染项目内顺序，**不按活动时间重排**（WS-3 的契约立场）。 */
export interface Project {
  id: string;
  path: string;
  title: string;
  status: ProjectStatus;
  session_ids: string[];
  created_at: string;
  updated_at: string;
}

/** DELETE /api/projects/{id} 的响应（软删除结果）。
 *
 *  `detail` 是后端写好的中文文案，**必须原样展示**：它明确说「会话与目录都没删」，
 *  是 AC5 要的那句「不让人误以为会话连坐消失」的唯一权威来源（前端不自己编）。 */
export interface ProjectDeleted {
  id: string;
  deleted: boolean;
  sessions_detached: number;
  detail: string;
}

/** 一个子目录条目（`GET /api/host/dirs`，ADR-0028 D2）。
 *
 *  `path` 是宿主侧的**真实绝对路径**——这正是该端点存在的理由：浏览器拿不到真实
 *  路径（`<input type=file>` 只给 `C:\fakepath\…`，Web 平台没有目录路径 API），
 *  所以候选路径只能由宿主端列举出来。`name` 与 `path` 都由后端给，前端零拼接。 */
export interface HostDirEntry {
  name: string;
  path: string;
}

/** 目录列举结果（`GET /api/host/dirs`，ADR-0028 D3/D4）。
 *
 *  `path === null` = **根模式**（请求没带 `path`）：`entries` 是盘符/根列表。
 *  此时"当前目录"并不存在——界面据此禁用「向上」与「选择此目录」，而不是假装
 *  当前在某个路径上。
 *  `truncated` = 子目录数超过后端上限（500），`entries` 只含**排序后**的前 500
 *  条：必须如实提示，否则用户会以为"这个目录里就这么多"。 */
export interface HostDirsListing {
  path: string | null;
  parent: string | null;
  truncated: boolean;
  entries: HostDirEntry[];
}

/** 记忆归属范围（后端 `memory/types.py::MemoryScope`）。
 *
 *  `session` 的记忆按**会话**归属；HTTP 用户入口只暴露 `user`（浏览会话记忆需要
 *  可信的会话绑定，MEM-4 明确不在范围）。类型上保留两者：模型工具侧与未来入口
 *  都可能出现 session 行，管理面必须能如实渲染而不是把未知值当 user。 */
export type MemoryScope = 'user' | 'session';

/** 一条记忆（后端 `web/memory.py::MemorySummary`，GET /api/memories 的元素）。
 *
 *  `content` 是**权威记录里的正文**（不是向量检索的投影——管理界面要的是"我记住
 *  了什么"，不是"哪几条最像某个 query"）。`metadata` 已由后端剥掉 provider 内部
 *  载荷（`public_metadata`），前端只渲染 `content` / `created_at` / `scope`。
 *  `created_at` 是后端给的 ISO 字符串，前端零解析、零改写（格式化只在展示层）。 */
export interface MemorySummary {
  id: string;
  content: string;
  scope: MemoryScope;
  metadata: Record<string, unknown>;
  created_at: string;
}

/** DELETE /api/memories/{id} 的响应（硬删成功）。
 *
 *  **硬删不可恢复**（不是软删/回收站）：后端 `forget` 真的移除记录行与索引。
 *  失败语义在后端是**显式**的：id 不存在 → 404、不属于当前入口 → 403、
 *  记忆能力没启用 → 503（前端据此区分"没了"/"不给删"/"未启用"）。
 *  503 自身还分两种（#225）：`detail.code = not_configured/disabled/missing_settings`
 *  = 配置状态（面板说"记忆未启用"），`init_failed` = 装配失败（错误条 + 重试）。
 *  判别走 `code`，不走文案（见 `lib/api.ts` 的 `isMemoryFault`）。 */
export interface MemoryDeleted {
  id: string;
  deleted: boolean;
}

/** Session summary from GET /api/sessions. */
export interface SessionSummary {
  session_id: string;
  event_count: number;
  first_event_time: string | null;
  last_event_time: string | null;
  /** 首条 user/message content（后端截断 128 字符；无则 null）——Session Rail
   *  标题零额外请求预填（后端 Gap 3）。events 扫描保留为 fallback。 */
  first_user_message: string | null;
  /** Langfuse trace id（后端 Gap 2）。Langfuse Phase 15 才接入，当前恒 null——
   *  UI 显示「未追踪」，属预期降级而非故障。 */
  trace_id: string | null;
  /** Langfuse trace 可点击 URL（契约 2d7f87a，ADR-0018 D7 延伸）：后端用官方
   *  get_trace_url(trace_id) 构造，含 host + project_id，前端零 URL 拼接。
   *  trace_id 与 trace_url 并列不互替：前者机器可读（Copy 命令），后者人类
   *  可点击（详情面板超链接）。未启用 Langfuse 两者都 null。 */
  trace_url: string | null;
  /** 会话所属项目（WS-3 / #153，后端 `SessionSummary.workspace`）。
   *  **未分组 = null**（历史遗留 / 未命名 workspace / 装配里没有项目索引）——
   *  后端绝不伪造（不变量 #21 同族）。分组 UI 按 `null` = 未分组渲染（#155）。 */
  workspace: WorkspaceRef | null;
  /** #171：是否已归档。**非可选**——与 `workspace` 同款理由：后端把它声明为必填
   *  （`web/app.py::SessionSummary.archived`），前端声明成可选就会让"漏读"变成
   *  `undefined`，于是已归档的行静默丢掉徽标、也躲过归档开关的过滤。
   *  这是「已归档」徽标与归档可见性过滤**唯一**的数据源。 */
  archived: boolean;
  /** #752：事件日志是否损坏（零可解析事件但有损坏行）。**非可选**——与
   *  `archived` 同款理由。前端据此渲染损坏徽标并引导至恢复入口，而不是让
   *  会话静默消失。 */
  corrupted: boolean;
  /** #1303 §3.3：看板四态投影（后端 `SessionSummary.product_state`）。
   *  `''` = 从未定义任务（= backlog）；其余为
   *  `executing` / `pending_verification` / `deliverable` / `accepted`。
   *  **非可选**——与 `archived` 同款理由：漏读会变成 `undefined`，看板把
   *  每一行都静默渲染成 backlog（假事实）。本票只加类型，UI 消费在 T2。 */
  product_state: string;
  /** #1303：产品四态最后一次**跃迁**的事件时刻——看板 ack 比较键的**唯一**来源。
   *  同态事件（如 model/completed）不刷新它（Orca
   *  `agent-attention-acknowledgement.ts` 的比较形状：按状态起始比较，不按 updatedAt）。
   *  从未定义任务时为 null。 */
  product_state_changed_at: string | null;
  /** #1303：会话在等你什么：`'input'` / `'approval'` / null（仅 `executing` 时有值）。 */
  attention_kind: 'input' | 'approval' | null;
  /** #1303：注意力横幅文案，与 `attention_kind` 同源（如「待回答：…」）。 */
  attention_summary: string | null;
  /** #1308：最后一条用户消息 / 最后一条 agent 文本（后端写入侧截断 128 字符）。
   *  从未出现为 null（不伪造）。**非可选**——与看板四字段同款理由：漏读会变成
   *  `undefined`，卡片正文静默渲染成「没有消息」。 */
  last_user_message: string | null;
  last_agent_message: string | null;
}

/** `POST/DELETE /api/sessions/{id}/archive` 的成功回执（#171）。
 *  `archived` 是**动作后**的真值（幂等：重复归档仍是 true）。 */
export interface SessionArchived {
  id: string;
  archived: boolean;
}

/** `DELETE /api/sessions/{id}` 的成功响应（硬删回执，#172 / ADR-0029）。
 *
 *  与 `ProjectDeleted`（软删）**刻意不同形**：那个带 `sessions_detached` 与 `detail`
 *  来解释"会话没被删"，这里走到 200 就是**东西没了**——没有墓碑、没有回收站，
 *  也没有"半删"状态可表达。后端 schema 用 `Literal[True]` 把这件事钉死
 *  （`web/app.py::SessionDeleted`），前端类型照抄同一个字面量：调用方因此写不出
 *  一个无意义的 `if (receipt.deleted)`（那问题在客户端根本不存在）。
 *
 *  `events` = 删除前事件日志的条数（**删除前**取——删完只剩文件系统，无从统计）；
 *  `detached_from_projects` = 本次从几个项目账本里摘掉了它（正常 0/1）。两者是
 *  确认回执的唯一数据来源：前端不自己数，也不猜。 */
export interface SessionDeleted {
  id: string;
  deleted: true;
  events: number;
  detached_from_projects: number;
}

/**
 * Token 用量形状——model/completed.data.usage 与 run/completed.data.usage_total
 * （后端 Gap 1）。AgentEvent.data 是宽松 Record<string, unknown>，此接口是
 * projection 边界窄化解析的契约文档：**逐维可空**——某一维缺席 / 非数 / 非有限
 * （`Infinity` / `NaN`）时该维为 `null`（= 该维未知 / 不可采信），UI 显示「—」；
 * 其余维照常是整数。**绝不部分伪造、不补 0**。未知逐维**粘性**：某维一旦转 `null`，
 * 后续累计不得再从 0 或旧值起算（与后端 `_accumulate_usage` 同语义）。
 */
export interface UsageStats {
  prompt_tokens: number | null;
  completion_tokens: number | null;
  total_tokens: number | null;
}

// ── View-models (projection output) ──

/** 空状态示例任务注入 Composer 的载荷（对象引用变化即触发注入）。 */
export interface PresetTask {
  text: string;
  id: number;
}

/** 分离投递（窗外落定）迟到的失败：把没送出去的原文还给 Composer（#1148）。
 *
 *  **对象包装是承重的**，不是装饰：状态若直接是裸 `string`，同一段文本连续失败两次
 *  时 `Object.is(同一段, 同一段)` 相等 ⇒ React 跳过重渲染 ⇒ 回填 effect 不触发，
 *  第二次的草稿就被吞掉——而"重发一次、又失败一次"正是这条路径的常态。每次
 *  `{ text }` 都是新引用，故每次都算一次注入。 */
export interface FailedDraft {
  text: string;
}

/** 会话呈现模式——conversation 永远属于 mode 指向的会话（编译期保证）。
 *
 * - idle：无选中会话（空状态）。
 * - live：正在流式创建/跟随的新会话；sessionId 为 null 表示 POST 已发出、
 *   首帧尚未确认（session_id 由 SSE 帧注入）。
 * - viewing：查看（历史重建）中的会话。
 *
 * 迁移规则：live → viewing 只发生在流结束/出错/取消时；viewing/live 之间切换
 * 由 selectSession 处理（切走即放弃当前流，幂等）。
 */
export type SessionMode =
  | { kind: 'idle' }
  | { kind: 'live'; sessionId: string | null }
  | { kind: 'viewing'; sessionId: string };

export interface ToolCall {
  tool_call_id: string;
  name: string;
  args: Record<string, unknown>;
  /** DSH 四态语义（冻结决策 "Unique Product Signatures" 第 69 行）：
   *  running（进行中）| success（成功）| failed（失败）| stopped（被中断，≠ error）。 */
  status: 'running' | 'success' | 'failed' | 'stopped';
  result?: unknown;
  /** before/after 内嵌 "use <读回工具>(<id>)" marker 时 archived=true + artifactId
   *  ——diff 内容已归档到 artifact，视图渲染占位态。
   *  `artifactTool` 是 marker 里**后端实际建议**的读回工具名（S3 → `inspect_artifact`，
   *  MinIO / Local → `read_artifact`）：回显与复制都用它，不在前端替换（#186 AC4）。 */
  diff?: {
    before: string;
    after: string;
    truncated: boolean;
    archived?: boolean;
    artifactId?: string;
    artifactTool?: string;
  };
  /** 失败分类（#1429 F1）：`tool/result` 的序列化信封 `{ok, message, error_code}`
   *  里 `ok=false` 时的错误码与文案。**投影期解析一次**——视图不再回头拆
   *  `result` / `raw_result`（`result` 在 `data` 为空时只保留 message 字符串，
   *  error_code 在那里已经不存在了）。成功 / 无信封 = 字段缺席。 */
  error?: ErrorShape;
  started_at?: string;
  completed_at?: string;
  /**
   * Raw event payloads (Trace Density Raw tier — Brief "Raw = 原始事件 JSON").
   * Verbatim shallow copies of the projection source events (type/time/step_id/data);
   * never fabricated, never synthesized from parsed fields.
   */
  raw_call?: Record<string, unknown>;
  raw_result?: Record<string, unknown>;
  /** Artifact produced by this tool call when output overflows the inline limit.
   *  Set by artifact/created event (Phase 5). Inspector fetches via inspect_artifact. */
  artifact?: ArtifactRef;
  /** T3（#96）：流式输出缓冲（tool/output_delta 逐段累积；按事件序保 channel）。 */
  output?: ToolOutputChunk[];
}

/** T3（#96）：工具输出流块（契约 C2 tool/output_delta）。
 *  channel 保真（stdout/stderr 分色，视觉可合并）；相邻同通道 delta 由投影
 *  合并进尾块，数组规模有界。result 到达后 chunks 保留（流式内容不丢弃）
 *  ——渲染优先 chunks，缺失回退既有 result 路径（视图不双写）。 */
export interface ToolOutputChunk {
  channel: 'stdout' | 'stderr';
  text: string;
}

/** Large tool output offloaded to the ArtifactStore (Phase 5, spec 06 §15).
 *  The model only sees a summary + this ref; the full content lives in storage.
 *
 *  三个元数据字段**可空**（#186 AC5 / #185 AC4）：`size` / `mime_type` /
 *  `source_tool` 由 `ArtifactStore` 决定是否持久化——MinIO 不持久化
 *  `source_tool`，S3 持久化。缺了就是 `null`，**不填默认值**：一个编出来的
 *  `'application/octet-stream'` 或 `0` 会让界面显示一个并不存在的字节数。 */
export interface ArtifactRef {
  artifact_id: string;
  size: number | null;
  mime_type: string | null;
  source_tool: string | null;
}

/** #186：`GET /api/sessions/{sid}/artifacts/{aid}` 的一行（后端 `ArtifactSlice.lines`）。
 *
 *  `truncated`/`full_length` 只在**该行超长被截断**时出现——原行保留在 artifact 里，
 *  视图据此如实标记"此行有省略"，不把半截行当完整行。 */
export interface ArtifactSliceLine {
  line_number: number;
  text: string;
  truncated?: boolean;
  full_length?: number;
}

/** #186：外置产物的**局部**读取结果（后端 `ArtifactSlice`，`storage/artifact.py`）。
 *
 *  `truncated` 是"返回内容不完整"的并集（行数截断 ∪ 字符截断）——界面必须如实显示，
 *  否则用户会以为这就是全文。`total_lines` 是全文行数（不是返回行数）。 */
export interface ArtifactSlice {
  artifact_id: string;
  lines: ArtifactSliceLine[];
  total_lines: number;
  returned_lines: number;
  truncated: boolean;
}

export interface ModelSegment {
  /** Accumulated streamed text so far (from model/delta legacy / text/delta durable). */
  text: string;
  status: 'streaming' | 'done';
}

/** 推理块状态（T2 #95）——块生命周期与原语层的共享别名（reasoningCursor /
 *  disclosure 引用此处，单一来源）。 */
export type ReasoningStatus = 'streaming' | 'completed' | 'interrupted';

/** T2（#95）：推理/进度块（契约 C1 reasoning 事件族，S1 双来源共用一种块）。
 *  source=model = provider 思考（reasoning_content）；source=agent = agent 进度
 *  叙述。completed/interrupted 后不可变（spec 02 §8.1），迟到 delta 丢弃。
 *  visibility=internal 的事件永不投影为本块（spec 02 §15 硬边界）。 */
export interface ReasoningBlock {
  /** 稳定聚合键（data.block_id；缺失时投影合成 `r:{step}:{seq}`，重放确定）。 */
  blockId: string;
  source: 'model' | 'agent';
  /** 累积流文本（折叠前读视口与展开面消费同一份缓冲——两视图永不失同步）。 */
  text: string;
  status: ReasoningStatus;
  started_at?: string;
  completed_at?: string;
}

export interface Turn {
  step_id: number;
  /** User input that kicked off this turn. */
  user_message: string;
  /**
   * #825（MM-04）：该轮 `user/message` 携带的图片引用（`data.attachments`，形状见
   * `lib/attachmentRefs.ts::ImageAttachmentRef`）。**引用而非字节**——字节永远从受控端点
   * `GET /api/sessions/{id}/attachments/{aid}/content` 取回（不变量 #15：事件流里没有 base64）。
   * 缺省 = 该轮没有附图（旧版后端 / 纯文本轮次），渲染层据此不渲染图片区。
   */
  user_attachments?: ImageAttachmentRef[];
  /**
   * Latest model segment (kept for streaming caret + existing consumers).
   *
   * INVARIANT: `model === segments[latest model activity's index]` — the same
   * object, not a copy. applyEvent's clone breaks this alias (it clones model
   * and segments separately), so it re-aligns the reference after cloning;
   * mutations to one must stay visible through the other. If this field is
   * ever removed, the re-alignment step in applyEvent goes with it.
   */
  model: ModelSegment;
  /** All model segments in event order — one LLM burst each (execution chain). */
  segments: ModelSegment[];
  tools: ToolCall[];
  /** Execution chain in true event order: model bursts ↔ tool calls interleaved. */
  activities: TurnActivity[];
  status: 'streaming' | 'done' | 'failed';
  started_at?: string;
  completed_at?: string;
  /** Phase 12 白盒透明（ADR-0014 #69）：tool/failure-guard 落所在轮——
   *  soft 渲染为系统提示条，hard 渲染为终止标记。 */
  notices?: RunFailureGuard[];
  /** Phase 13 Multi-Agent（ADR-0015）：agent/delegation-started 创建节点、
   *  finished 按 child_session_id 回填——turn 级编排事实（与 notices 机制对齐，
   *  ConversationState 不加全局字段）。 */
  delegations?: Delegation[];
  /** Harness 注入纠正消息的来源标记（user/message data.injected_by）——
   *  非真人输入，渲染为系统提示条而非用户气泡。 */
  injected_by?: string;
  /** T9 #139：本轮 run 的轮次索引（1-based，来自 run/started data.turn_index）。
   *  per-turn 事实——同轮所有事件共享，供 TurnView 渲染「第 N 轮」标签。
   *  null = 该轮未携带该字段（旧版后端 / 非 run 起始路径）。 */
  turn_index: number | null;
  /** BUG-001 fix：user/message 事件的 seq（持久事实），用作 fork 锚点。
   *  后端 POST /forks 要求 from_seq 是 user/message 的 seq；
   *  此前传 turn.step_id（resolveStep 合成值）→ 422。
   *  null = 该轮没有 user/message 事件（不应该出现，但防御性处理）。 */
  user_message_seq: number | null;
  /** ADR-0030（#196）§4.5.1：该轮的问句被编辑取代（`message/superseded` 收到后
   *  投影置位）——渲染层据此把**整轮**从视图中移除（§4.5.1：旧回答段直接删掉
   *  不显示，不加"已改写"标记；用户裁定）。事件照旧保留在 events 日志（不变量
   *  #3 append-only），只影响视图。 */
  superseded?: boolean;
  /** T2（#95）：reasoning 块字典（按 blockId 索引；顺序事实在 activities——
   *  reasoning 与 model/tool 是 S2 兄弟节点）。delta 高频更新走 COW 单块替换。 */
  reasoningById?: Record<string, ReasoningBlock>;
  /** #1017：本轮收到的 `memory/recalled` 事件（verbatim 引用——事件流仍是唯一
   *  真相，展开详情由 RecallNotice 按 seq/run_id 对账 /memory-recalls）。
   *  后端每 run 至多 append 一条（recall.py 的 context select）；投影按「事件
   *  到达时的最后一轮」归属（append-only 流里 user/message 建轮 → run/started
   *  → recalled 的顺序恒成立）。copy-on-write 契约与 notices/delegations 同：
   *  cloneTurn 浅拷贝数组，变更必须整体 reassign。 */
  recalls?: AgentEvent[];
  /** #1017 审查 P3：本轮 run 的归属戳（run/started 信封携带的 run_id）——
   *  memory/recalled 归位时的 run_id 校验锚（两侧都在且不等 = 乱序回跳，
   *  弃挂防静默错挂）。缺省 = 该轮尚未收到 run/started（防御）。 */
  run_id?: string | null;
}

/** RepeatedToolFailureGuard 触发记录（tool/failure-guard 事件，ADR-0014 #69）。
 *  soft = 注入 user-role 纠正消息；hard = 终止本轮（end_run）。 */
export interface RunFailureGuard {
  level: 'soft' | 'hard';
  tool_name: string;
  consecutive_failures: number;
}

/** Multi-Agent 委派（agent/delegation-started / finished，Phase 13 ADR-0015）。
 *  父流白盒编排事实：child 的完整多轮历史在 child 自己的 session（后端 Gate 4
 *  不变量），父流只有 start/finish 两个锚点。阻塞语义：finished 返回即 child
 *  已终态。
 *
 *  status 说明：契约冻结 finished.status ∈ {completed, failed}（无中间态）。
 *  前端视图态在此基础上扩展两个——running（started 已到、finished 未回填）与
 *  stopped（父 run 中断时未回填的委派，finalizeRun settle；中断 ≠ 错误，与
 *  tool 同一 DSH 语义域）。stopped 不是契约值，只由前端投影产生。
 *
 *  copy-on-write 契约：delegations 数组与 tools 同规则——cloneTurn 会浅拷贝
 *  数组，但变更必须整体 reassign（或经 pushDelegation），禁止对克隆前共享的
 *  数组原地 push（会污染旧 turn 引用）。 */
export interface Delegation {
  /** 子代理 profile 名：'research_review' | 'coding'（V1 内置）。 */
  target: string;
  /** 给 child 的完整任务描述（自洽，父对话不含在内）。 */
  task: string;
  /** child 独立会话 id——钻取主键，UI 可见可复制。 */
  child_session_id: string;
  status: 'running' | 'completed' | 'failed' | 'stopped';
  /** 结构化结果的文字摘要（可能带后端 #86 溢出截断指针后缀）。 */
  summary?: string;
  started_at?: string;
  completed_at?: string;
}

/** One entry of a turn's execution chain, in true event order (Trace Ladder). */
export type TurnActivity =
  | { kind: 'model'; /** Index into turn.segments. */ index: number }
  | { kind: 'tool'; tool_call_id: string }
  | { kind: 'delegation'; child_session_id: string }
  | { kind: 'reasoning'; blockId: string };

/** Context compaction record (context/compacted event, Phase 5 spec 06).
 *  Run-level metadata — the Inspector Context panel surfaces these. */
export interface ContextCompaction {
  compacted_turn_count: number;
  summary_message_count: number;
  token_estimate: number;
  fallback_used: boolean;
  time?: string;
}

/** A tool operation that crashed mid-flight and needs human reconciliation
 *  (operation/reconcile-required event, Phase 4/5 spec 07 §13).
 *  Surfaces in the Inspector as an approval queue item. */
export interface ReconcileRequired {
  tool_call_id: string;
  tool_name: string;
  args_identity: string;
  state: string;
  time?: string;
}

/** Pending interactive approval — tool/approval-requested event (#37, PRD §2.2).
 *  Runtime pauses at ToolExecutor._check_approval until user resolves via
 *  POST /api/sessions/{id}/approve. ApprovalCard renders this inline. */
export interface PendingApproval {
  approval_id: string;
  tool_name: string;
  tool_call_id: string;
  action_type: string;
  title: string;
  description: string;
  arguments_preview: Record<string, unknown>;
  permission: string;
  policy: string;
  reason: string;
  allowed_decisions: string[];
  time?: string;
  /** 该审批所在 run 已终结（completed/failed/interrupted）仍未被 permission/resolved
   *  配对 → 后端审批队列已随 run GC（session/service.py:1233-1241），决策永不可能
   *  再提交（POST /approve → 404）。判据全部来自事件流，无需新 API。
   *  ApprovalCard 据此渲染只读失效态，不再提供必然失败的批准/拒绝按钮。 */
  stale?: boolean;
}

/** 已裁决的审批 —— `permission/resolved` 事件（#184，Inspector PERMISSION 段）。
 *
 *  为什么需要单独一条：`pending_approvals` 是**队列**（决议即移出），所以"裁决结果"
 *  在投影里无处可查。Inspector 要如实回答"这个会话批过什么"，就必须把决议留痕。
 *
 *  `tool_name` / `policy` 从**同一 approval_id 的请求**带过来（请求必先于决议到达）；
 *  配不上对（例如事件窗口从中间开始）时留空 → 渲染 `—`，不猜。 */
export interface ApprovalDecision {
  approval_id: string;
  /** deny / approve_once / approve_session / approve_policy（后端 PermissionDecision）。 */
  decision: string;
  reason: string;
  /** 同 approval_id 请求里的工具名；配不上对时 undefined（不猜）。 */
  tool_name?: string;
  time?: string;
}

/** `run/paused.data.continuation`（`03 §3.4`：已完成 / 剩余 / 阻塞 / 下一步安全动作）。
 *
 *  只做**形状宽容读**：四个键缺任一 ⇒ 整体 null（不补齐、不用空串占位）——
 *  确定性 continuation 与模型 closeout 都按同一契约落盘，读到畸形就如实说"没有
 *  continuation"，而不是编一个空壳让 UI 看起来有内容。 */
export interface RunContinuation {
  completed: string[];
  remaining: string[];
  blockers: string[];
  next_safe_action: string;
}

/** 四维账目里的一维读数（`#313`）：`null` = 载荷没带该维（老暂停 / 字段缺失），
 *  **不是** 0（`11 §6.1` 的不可得 ≠ 0）。
 *
 *  `cost_usd` 在 wire 上是十进制**字符串**（二进制浮点相等不是契约），这里原样保留
 *  字符串，不做 float 化——要算差值请用 `lib/runBudget.ts` 的十进制减法。 */
export interface RunBudgetDimensionFacts {
  agent_turns: number | null;
  model_requests: number | null;
  total_tokens: number | null;
  cost_usd: string | null;
  /** `#314`：已**接纳**的逻辑工具调用总数（一次多调用批次里的每条各算一格；
   *  ToolExecutor 的 retry **不**再各算一格）。载荷没带 ⇒ null（T6 之前的暂停
   *  快照），**不是** 0。 */
  tool_calls: number | null;
  /** `#314`：真实执行尝试总数（含 retry，含失败与取消的尝试）。与 `tool_calls`
   *  是**两个 counter，不是别名**（`02 §5.1`）。 */
  tool_attempts: number | null;
  /** `#314`：工具名 → 已接纳逻辑调用数。null = 未知（旧快照），`{}` = 一个都没调
   *  ——两者必须可分辨（同 `cost_usd` 的"缺失 ≠ 0"口径）。 */
  tool_calls_by_tool: Record<string, number> | null;
  /** `#314`：工具名 → 实际尝试次数；与上一张表同构（各占一维）。 */
  tool_attempts_by_tool: Record<string, number> | null;
}

/** `data.limits.run` 的**四维** ceiling 视图（`#313`）：键名是载荷自己的 `max_*`
 *  形态（与 `run_budget.RunLimits` 的字段名逐字相同，也与恢复请求 `budget.run` 的键
 *  逐字相同——同一个名字在三个地方，别在前端另起同义词）。`null` = 该维**没配**
 *  ceiling（unlimited，不是 0）。
 *
 *  `#314` 的 per-tool 配额**不是第五个 `max_*` 键**：它是"一维变多维"的那一维
 *  （工具名 → 绝对 ceiling），所以另起一个映射字段；`{}` = 一个工具配额都没配
 *  （unlimited），null = 载荷没带这张表。 */
export interface RunLimitsFacts {
  max_agent_turns_total: number | null;
  max_model_requests: number | null;
  max_total_tokens: number | null;
  max_cost_usd: string | null;
  /** `#315` 的 deadline 维：RFC 3339 UTC 绝对时刻**文本**；null = 没配 deadline。
   *  它不是"第五个 `max_*`"（判的是时刻先后，不是 consumed 与 ceiling 比大小），
   *  但 wire 形状同样是 `limits.run` 的一个键，所以与四维平级地放在这里。 */
  deadline_at: string | null;
  /** `#314`：per-tool 绝对配额（工具名 → 正整数）。 */
  tool_call_limits: Record<string, number> | null;
}

/** #537：run 作用域四维消耗的**运行中镜像**（前端从事件流折叠；TopBar 徽标数据源）。
 *
 *  派生口径与后端 `run_budget.consumed_from_events` 逐条对齐（同一事件、同一计数点）：
 *  - `agent_turns` = MODEL_COMPLETED 计数；
 *  - `model_requests` = MODEL_REQUEST 计数；
 *  - `total_tokens` = MODEL_REQUEST `data.usage.total_tokens` 累加，某请求缺 ⇒ 粘性
 *    null（后端同口径：不可得 ≠ 0，绝不写 0 冒充）;
 *  - `cost_usd` = MODEL_REQUEST `data.cost_usd` **十进制字符串**累加（wire 上是文本，
 *    绝不 float 化），粘性 null 同上。
 *
 *  与暂停面板的 `consumed_dimensions`（后端权威快照）不是两套账：前者是同一派生
 *  规则在前端的连续折叠，两者经 `runBudget.budgetBadgeFacts` 同源对拍。 */
export interface RunBudgetConsumedFacts {
  agent_turns: number;
  model_requests: number;
  total_tokens: number | null;
  cost_usd: string | null;
}

/** `run/paused` 的折叠结果（`#312` T4）：一个**非终态**的暂停事实。
 *  语义边界（`#305` PRD / `03 §5`）：暂停只收口**当前这段执行区间**，逻辑 run 仍在场
 *  ——所以它不是 completed / failed / interrupted / NEED_RECONCILE 中的任何一个，
 *  UI 必须能单独认出来（本字段存在 + `run_status === 'paused'`）。
 *
 *  字段全部来自事件真值（不变量 #22），名字刻意与后端载荷键对齐，方便逐字段对照
 *  （`agent_harness.agent.run_budget.build_pause_data`）：
 *  - `version` ← `data.budget_version`：CAS 的比较对象，恢复请求原样带回
 *    （陈旧 ⇒ 后端 409，零副作用）。
 *  - `consumed_agent_turns` ← `data.consumed.agent_turns`：**暂停那一刻的账**（快照，
 *    不是重算值）——恢复保留它，UI 显示它。
 *  - `run_limit` ← `data.limits.run.max_agent_turns_total`：绝对 ceiling；
 *    **null = 无 ceiling**（`11 §6.1`：不可用 ≠ 0，绝不渲染成「还剩 0 轮」）。
 *  - `consumed_dimensions` / `run_limits` ← `data.consumed` / `data.limits.run` 的
 *    **四维**视图（`#313`）：暂停可能落在 requests / tokens / cost 上，只读 turn 那一维
 *    会把"被 requests 卡住"显示成"消耗 0 轮、无上限"。两者为 null 表示载荷没带这组键
 *    （老暂停），不是"四维都是 0"。
 *  - `local_fuse` ← `data.limits.local`：单实例保险丝。命中它时**没有** run ceiling
 *    可抬（要改的是部署/档位预算），故两种暂停原因的恢复动作不同，分开存。
 *  - `trace_id` 恒有键、可为 null（暂停不合成 trace URL）。 */
export interface RunPausedInfo {
  /** 被暂停的逻辑 run——恢复请求必须原样带它（不许换 run_id）。 */
  run_id: string;
  /** `data.budget_version`：CAS 版本，恢复时回传为 `expected_version`。 */
  version: number;
  /** 暂停事件自己的 seq（`run/paused` 的 durable 位置）——对账/去重用。 */
  pause_seq: number | null;
  /** 暂停原因（`03 §3.4` 的取值域）：`budget_exhausted` 或 `deadline`（`#315`）；
   *  `stuck` 属 `#317`。两条原因对应**不同的恢复动作**：前者抬某个 ceiling，后者换
   *  一个新的未来时刻——面板据此换文案（`runBudget.pauseReasonLabel`），不合并成一个
   *  "预算问题"。 */
  reason: string;
  /** 命中的维度：四个 run 维之一、`local.max_agent_turns`，或 `run.deadline_at`（`#315`）。 */
  trigger_dimension: string;
  consumed_agent_turns: number;
  /** run 作用域绝对 ceiling；null = 未配（无 ceiling，不是 0）。 */
  run_limit: number | null;
  /** `#313`：四维消耗快照（`data.consumed`）；载荷没带 ⇒ null（不是全 0）。 */
  consumed_dimensions: RunBudgetDimensionFacts | null;
  /** `#313`：run 作用域四个绝对 ceiling（`data.limits.run`）；载荷没带 ⇒ null。 */
  run_limits: RunLimitsFacts | null;
  /** local 作用域保险丝快照；事件没带（旧/畸形载荷）时为 null。 */
  local_fuse: { max_agent_turns: number; source: string } | null;
  /** 暂停那一刻的续跑指引；形状不合契约时 null（不伪造进度）。 */
  continuation: RunContinuation | null;
  /** `model` = 预算内那次有界 closeout；`deterministic` = 只由持久事实组装。 */
  closeout_source: string;
  /** 恢复前置条件（**空数组** = 该暂停不需要额外证据）：`budget_exhausted` 与
   *  `deadline` 两类暂停都是空的（`03 §3.4`）——deadline 的恢复依据是"点名一个未来
   *  时刻"，那是恢复请求自己的字段，不是额外证据（`#317` 的 stuck 才会有非空项）。 */
  resume_requirements: string[];
  trace_id: string | null;
  input_request_id?: string | null;
}

export type ConstraintInputChoice =
  | 'replace_persistently'
  | 'current_task_only'
  | 'keep_existing'
  | 'custom';

export interface ConstraintInputAnswer {
  request_id: string;
  choice: ConstraintInputChoice;
  custom_text?: string;
}

export interface PendingConstraintInputRequest {
  request_id: string;
  run_id: string;
  fact_id: string;
  old_value: string;
  candidate: string;
  question: string;
  source_event_id: string;
  source_event_seq: number;
  choices: Array<{ id: ConstraintInputChoice; label: string }>;
  answer: ConstraintInputAnswer | null;
}

/** #1204：`ask_user` 通用提问的一个可选项（对齐工具端 `ask_user.py::AskOption`）。 */
export interface AskUserOption {
  label: string;
  description?: string;
}

/** #1204：`ask_user` 的一道题（对齐工具端 `AskQuestion`：1–4 题/卡、2–4 选项/题）。
 *
 *  `header` 是卡片级 scope chip 的来源（用户裁决 B2：多题共用一个 scope 标签，
 *  不为每题另加 chip）——工具端仍按 ≤12 字符存参。 */
export interface AskUserQuestion {
  question: string;
  header: string;
  options: AskUserOption[];
  /** 推荐选项下标（0 基）；工具端已校验在 range 内。渲染为"推荐"描边小标。 */
  recommended?: number;
}

/** 一题的作答值（wire 形态）：选中选项给 `label`、填自定义给 `custom_text`。
 *  两者互斥；工具端把只填自定义的那支归一为 `label = custom_text`。 */
export interface AskUserAnswerValue {
  label?: string;
  custom_text?: string;
}

/** 一题的最终答案。`answer` 为 null 即该题被跳过/留空（用户裁决 A1）。 */
export interface AskUserQuestionAnswer {
  question: string;
  answer: AskUserAnswerValue | null;
}

/** #1204：`ask_user` 整卡答案（`resume_basis: 'user_input'` 的 `input_request` 形态）。 */
export interface AskUserAnswer {
  request_id: string;
  questions: AskUserQuestionAnswer[];
}

/** #1204：`kind == "ask_user"` 的待回答请求——对话流内嵌卡片的数据源。 */
export interface PendingAskUserRequest {
  request_id: string;
  run_id: string;
  questions: AskUserQuestion[];
  answer: AskUserAnswer | null;
  /** #1284：显示用超时分钟数（后端随请求快照落盘，投影已归一）。卡片只渲染
   *  这个数，与后端注入消息同一份快照。缺省（旧事件无快照）= 卡片渲染不带数字的
   *  中性提示（零伪造）。 */
  timeout_minutes?: number;
}

/** #1356：计划审批的三裁决（对齐后端 `service.py::_PLAN_DECISIONS` 与
 *  `web/app.py::InputRequestAnswer.decision` 的值域）。 */
export type PlanApprovalDecision = 'approve' | 'revise' | 'reject';

/** #1356：`plan_approval` 的答案 wire 形态（`resume_basis: 'user_input'` 的
 *  `input_request` 第三支）。`feedback` 只在 revise / reject 时有意义——后端对
 *  「approve + feedback」直接 422（静默丢弃用户写的字比拒绝更糟）。 */
export interface PlanApprovalAnswer {
  request_id: string;
  decision: PlanApprovalDecision;
  feedback?: string;
}

/** #1356：`kind == "plan_approval"` 的待裁决计划——对话流内嵌卡片的数据源。
 *
 *  `plan_markdown` 是**全文**（不是摘要）：卡片要能让人在不批准的前提下读懂计划，
 *  所以正文随请求快照走，`artifact_id` 只是同一份内容的持久引用（模型批准后按引用
 *  回读，不必在上下文里再灌一遍）。 */
export interface PendingPlanApprovalRequest {
  request_id: string;
  run_id: string;
  plan_markdown: string;
  touched_files: string[];
  /** 计划正文的 artifact 引用（后端落盘；旧事件缺失 = 空，卡片不显示引用行）。 */
  artifact_id?: string;
  /** 正文指纹：审批后模型侧可核对「批的就是这份」。缺失即不显示（零伪造）。 */
  plan_sha256?: string;
  answer: PlanApprovalAnswer | null;
}

export interface ConversationState {
  session_id: string;
  /** 渲染轮次列表（#1731 / ADR-0059：**可变共享数组**，不再是快照副本）。
   *
   *  投影层原地替换元素（`replaceTurnAt`）与新轮 append（`withTurnAt` 的 `push`）——
   *  跨快照共享同一数组，旧 `ConversationState` 快照的 `turns` 会被后续事件**写穿**
   *  （同 `events` 的 append-only 语义，ADR-0037 D1）。**元素引用稳定**仍成立：
   *  未触及 turn 的对象引用不变（`React.memo(TurnView)` 的前提）。
   *  ⚠ 不要以 `turns` 引用为 memo/effect 依赖（引用不再换新 ⇒ 永不重算 ⇒ 陈旧渲染）；
   *  需要「turns 变更后重算」的消费端依赖 `turnsVersion`（见下）。
   *  例外边界：`applySupersedeShadow` 与 `finalizeRun` 仍整体 reassign 新数组（非每事件
   *  路径，本票不纳入拷贝点清零）——这两条路径后新 state 与旧快照的 turns 数组分叉
   *  （旧快照看不到这两类改写），但同样 +1 `turnsVersion`；无变化时不重赋值、不递增。 */
  turns: Turn[];
  /** `turns` 数组**内容变更次数**——「turns 又改了」的精确信号（#1731 / ADR-0059，
   *  体例照 ADR-0037 D2 `eventsVersion`）。
   *
   *  为什么需要它：`turns` 改成可变共享数组后引用**恒定**（刻意），而 `React.memo` /
   *  `useMemo` 比较的是引用相等 ⇒ 依赖 `turns` 的派生永不重算（陈旧渲染）。
   *  需要「turns 变更后重算」的 `useMemo` / `useEffect` 依赖**本字段**，不要依赖 `turns`。
   *  `turns.length` **不是**替代品：原地替换（delta、工具结果、artifact 附着等）不改
   *  长度；长度不变而内容变——用长度当版本号是用巧合代替契约。
   *
   *  语义边界（不得扩大解释）：初值 `0`；**每一次改写共享 turns 数组的写入 +1**：
   *  `replaceTurnAt` 原地替换一次 +1；`withTurnAt` 新轮 `push` 一次 +1；
   *  `applySupersedeShadow` 确有 turn 从非 superseded 变 superseded 时整体 reassign +1
   *  （无 turn 需要改写时不重赋值、不递增）；`finalizeRun` 确有 turn 被 settle 时整体
   *  reassign +1（无变化不递增）。不改写共享数组的路径不递增：去重短路（`return state`）、
   *  不经 `withTurnAt`/`replaceTurnAt` 的事件（如 `session/resumed`、不带 `run_id`/`turn_index`
   *  的 `run/started`）、quarantine 分支（只动 events/unknown_events）。
   *  **回调内提前 return 仍计一次 +1**：`withTurnAt` 在 `fn(turn)` 返回后无条件写回/追加
   *  （`projectToolResult`/`projectToolOutputDelta` 的 `toolIdx === -1`、`projectToolCall`
   *  去重、delegation 去重等 no-op 回调仍 +1）——它是 turns 写入次数信号，不是逐字段深度
   *  比较；多算一次无害，少算一次才是陈旧渲染。
   *  它**只**度量 turns 的写入次数——**不是**通用脏标记，不度量 events/tools/compactions
   *  （各归其字段或 eventsVersion），不替代 `step_id` / `seq` / `turnIndexByStep`。
   *  纯渲染层投影实现细节：**不进** SessionEvent、**不进** JSONL、不参与 resume / replay /
   *  fork 的任何对账。 */
  turnsVersion: number;
  /** #1732：`turns` 的 `step_id` → 下标侧索引（投影派生物，不是第二事实源；
   *  与 `projectHistory` / 增量 `applyEvent` 重建结果一致）。共享 append-only
   *  纪律（同 `seenSeqs` / `events`）：跨快照共享引用、绝不整体替换；已有条目
   *  **绝不改写**（无例外）。`withTurnAt` 护栏把对本快照**越界或 step 失配**的旧
   *  条目按「未登记」处理并在本快照建新轮，但**不写回**共享 Map（该条目对更长
   *  派生链可能仍有效）；仅 `!has(step)` 时首写登记。正常登记**首写保留首个下标**
   *  （重复 step_id 的退化输入对齐 `findIndex` 首匹配；末轮重复仍先命中
   *  `withTurnAt` 既有尾部快路，不静默改语义）。新轮登记在投影分支成功后才写入
   *  （抛错不登记，保 at-least-once 重投契约）。
   *  `turns` 只追加、不删除、不重排（#1731 起 `replaceTurnAt` 原地替换元素、
   *  `withTurnAt` 新轮 `push` 到共享数组；supersede 只改 `superseded` 标记，
   *  `finalizeRun` 只换元素引用）⇒ 有效条目的下标永不变。只存投影层：**不进**
   *  SessionEvent / 持久化 / JSONL。 */
  turnIndexByStep: Map<number, number>;
  /** The turn currently receiving events, if streaming. */
  active_step_id: number | null;
  /** `paused`（`#312`）= 逻辑 run 在预算到顶处**非终态**收口，等客户端抬高绝对
   *  ceiling 后以同一 run_id 续跑。它与 completed / failed / interrupted 并列而
   *  **不可互相替代**：暂停不写 run/completed|failed（后端不变量），前端也不许把
   *  它显示成三者之一——否则用户会把"等着被恢复"读成"已经结束"。 */
  run_status: 'idle' | 'running' | 'completed' | 'failed' | 'paused';
  /** run/failed.data.reason === 'cancelled'（客户端断连，df4f7d8→da394a9 批语义）
   *  时为 true——Run Pulse 显示「已取消」（中断 ≠ 错误，同 bash stopped 语义域）。 */
  run_cancelled: boolean;
  /** Run-level metadata for the Inspector (Phase 5 events). */
  compactions: ContextCompaction[];
  reconcile_queue: ReconcileRequired[];
  /** #1197 项 5A / #1264：压缩**进行中**——`compaction/start` 已到、`compaction/end` 未到。
   *  #1264（Shape A）起有渲染消费者：`App.tsx` 经 `Composer.compactionInProgress`
   *  渲染「正在压缩上下文…」，同时覆盖自动路径（run 循环内再压）与手动 `/compact`
   *  ——两条路径共用同一对事件，界面不维护第二套真相（不变量 #22）。
   *  后端 bracket 三事件背靠背落盘（`builder.py::compact_now`），故真机上本字段的
   *  可见窗口很短。详见 #1252。 */
  compaction_in_progress: boolean;
  /** Pending interactive approvals (#37, PRD §2.2).
   *  tool/approval-requested adds to this list; permission/resolved removes.
   *  Empty array = no pending approval (auto-approve or already resolved). */
  pending_approvals: PendingApproval[];
  /** 已裁决的审批（`permission/resolved`，到达顺序）。与 `pending_approvals` 互补：
   *  两者合计 = 本会话出现过的全部审批。Inspector PERMISSION 段据此显示"裁决结果"
   *  （#184）。决议事件**不改写**任何 `pending_approvals` 之外的状态。 */
  approval_decisions: ApprovalDecision[];
  /** 本会话**观测到的**审批阈值（`tool/approval-requested.data.policy`，逐事件折叠）。
   *
   *  为什么折叠而不是渲染时扫事件：扫描要 O(events)（"整个会话没有审批"是**最坏**情况，
   *  必须扫完），而这段在 Inspector 打开时每次渲染都会跑。折叠成字段后每事件 O(1)——
   *  与 `model` / `usage_total` 同一路数（投影的职责就是增量折叠）。
   *
   *  与 `session_permission_mode` 是**两件事**（#236 更正）：那个是"会话被定为哪一档"
   *  （F18-B #283 起会话内可改），这个是"审批真的发生那一刻，ToolExecutor 用的是哪一档"。
   *  观测不到就 null——不拿声明值冒充观测值（反过来也不行，两者可以合法地不同）。 */
  permission_policy: string | null;
  /** 本会话**当下生效**的权限档（`session/started.data.permission_mode`，与 `cwd` 同级；
   *  F18-B #283 起被 `permission/changed` 覆写）。
   *
   *  F15 #234 起这条事实有了家：创建会话时用户**显式改档才写键**——续聊 `POST /messages`
   *  的契约压根不收该键。`session/started` 一侧**只认第一条**（与后端
   *  `declared_permission_mode` 同一规矩：创建声明是定值，重放不得被后来的值改写）；
   *  F18-B #283 起后端支持会话内改档，改档以 `permission/changed` 落到这里、**最后一条胜**
   *  （ADR-0041 D3）——两段合起来才等于后端 `effective_permission_mode` 的优先级。
   *  创建时未声明、或事件窗口从中间开始 → null = "后端默认档"，不编字面值冒充。
   *
   *  消费者是 composer 的权限 pill（#236 / #283）：会话内显示这里的真值，用户改档即向
   *  后端 POST，成功后**重载该会话事件**让本字段重投影（不做乐观本地态）；新会话时才把
   *  本地选择当创建意图发出去。 */
  session_permission_mode: string | null;
  /** 本会话的 **cwd 锚**（`session/started.data.cwd`，与 `permission_mode` 同级；
   *  WS-1 / #151 的写侧，本字段是 Web 侧的读侧）。
   *
   *  归属 chip（#1028）的数据源：会话 cwd 与项目路径 canonical 精确相等是成员规则，
   *  把它显形出来，用户才知道当前会话是否落在某个已注册项目里。与
   *  `session_permission_mode` 同一「**只认第一条带值的 `session/started`**」口径——
   *  cwd 是创建期定值、写后不可变（`session/cwd.py`），重放/迟到重复投递不得改写。
   *  未声明（老日志 / 事件窗口从中间开始）→ null = "未知"，不编字面值冒充。 */
  session_cwd: string | null;
  /** Every event that flowed through the projection, in arrival order (verbatim).
   *  Timeline tab truth source — never filtered or reshaped (invariant #22).
   *
   *  ⚠ NOT a snapshot: `applyEvent` pushes into this very array in place, so an
   *  older `ConversationState` value shares it and its `events` keeps growing
   *  (deliberate hot-path trade-off — see the contract at `projection.ts`).
   *  Never key a `useMemo`/`useEffect` on `events` identity, and never stash it as
   *  a frozen "before": copy it, or derive what you need, before the next append. */
  events: AgentEvent[];
  /** `events` 数组**被 push 过的次数**——「又追加了」的精确信号（ADR-0037 D2 / N2 #271）。
   *
   *  为什么需要它：`events` 的引用被**刻意**固定（见上），而 `React.memo` / `useMemo`
   *  比较的是**引用相等** ⇒ 依赖 `events` 的派生**永不重算**（陈旧渲染，不是性能问题）。
   *  需要「events 追加后重算」的 `useMemo` / `useEffect` 依赖**本字段**。
   *  `events.length` **不是**替代品：去重短路那帧不 push、quarantine 分支 push，
   *  长度区分不了「长度不变而内容变」——用长度当版本号是「用巧合代替契约」。
   *
   *  语义边界（不得扩大解释）：初值 `0`；**每当 `events.push(...)` 真的执行一次就 +1**
   *  （重复 seq 的去重短路不递增，quarantine 分支递增）。它**只**度量 events 数组的
   *  append 次数——**不是**通用脏标记，不度量 turns/tools，不替代 `seq` / `run_id` /
   *  `seenSeqs`。纯渲染层投影实现细节：**不进** SessionEvent、**不进** JSONL、
   *  不参与 resume / replay / fork 的任何对账。 */
  eventsVersion: number;
  /** Events whose type didn't match any known case (UnknownSurfaceNode 协议,
   *  冻结决策第 69 行 "unknown 事件渲染为 raw 行兜底，永不静默丢弃")。
   *  Kept separately so Timeline / Inspector can surface them explicitly
   *  rather than dropping silently. Subset of `events`. */
  unknown_events: AgentEvent[];
  /** Run-level observability（后端 Gap 1/2）。全部来自事件真值，缺失即 null——
   *  UI 显示「—」/「未追踪」，绝不伪造 0：
   *  - model：最新携带 data.model 的 model/completed；
   *  - usage_total：run/completed.data.usage_total（权威聚合）覆盖前端对
   *    model/completed.usage 的累计值（运行中视图）。**外层 null** = 事件未携带
   *    usage 载荷（保留先前累计值）；**非 null 时各维仍可单独为 null**（该维未知 /
   *    不可采信，见 UsageStats）——外层可空与维可空相互正交，别把二者混为一谈；
   *  - cost_usd / trace_id / trace_url：run/completed 与 run/failed 对称携带
   *    （契约 2d7f87a——失败 run 也有可见 trace）；未启用 Langfuse 恒 null。 */
  model: string | null;
  usage_total: UsageStats | null;
  /** #1313 口径 B（会话累计）**S 槽**：会话内**所有已终态 run** 的权威值之和。
   *  - 语义：跨 run 累加、单调非减；失败 run 的已消耗也计入（#1313 裁决）。
   *  - 事件来源：`run/completed` 以 `data.usage_total` 的权威值累加进来；
   *    `run/failed` 以本 run 的流式累计（R）结转进来。
   *  - 缺失语义：`null` = 尚无任何终态 run（**不是** 0）；非 null 时各维仍可
   *    单独为 null（该维未知，见 UsageStats）——外层可空与维可空相互正交。
   *  - 与 `usage_total` 的区别：上面那个是 **run 级**槽（`run/completed` 直接覆盖、
   *    **run 边界不清零**——跨 run 混用正是 #1313 的根因；StepDetail RUN 段的
   *    `tokens` 行消费）；本字段是**会话级**账，run 边界不清零。顶栏取二者之和，
   *    见 `projection.displayedSessionUsage`。
   *  - 已知约束（不在本票 AC 内，只声明不改行为）：同一 run 内暂停→恢复后，
   *    `run/completed` 的 `usage_total` 可能仅为恢复后最后一次执行的切片
   *    （后端 #T5-F1 未裁决，前端无法区分切片与全量），此时顶栏累计可能小于恢复前；
   *    页面刷新后若回放窗口不完整，数字也可能小于刷新前（单调非减只在单次连续
   *    视图内成立，见 issue #1313「期望行为」末条）。 */
  session_usage_total: UsageStats | null;
  /** #1313 口径 B（会话累计）**R 槽**：**当前 run** 的流式累计（各次
   *  `model/completed.data.usage` 逐条累加）。
   *  - 事件来源：`model/completed` 累加；`run/started` 归零（赋 null）；
   *    `run/completed` 到达时被权威值**替换**（绝不叠加——防双计），
   *    `run/failed` 到达时结转进 S 后归零。
   *  - 缺失语义：`null` = 当前没有在累计的流式用量（未开跑 / 已收口）。
   *  - 为什么单独开槽而不复用 `usage_total`：后者的口径在 run 生命周期内会从
   *    「流式累加」变成「权威覆盖」，直接拿来当顶栏累计就会在 `run/completed`
   *    处出现数字变小的覆盖式跳变（#1313 的原始 bug）。 */
  run_usage_live: UsageStats | null;
  cost_usd: number | null;
  trace_id: string | null;
  trace_url: string | null;
  /** 最近一个携带 run_id 的事件的 run 归属（PRD §8.2 Inspector 头部 Run ID）。
   *  事件真值，缺失即 null——UI 隐藏该位，不回退 session_id 冒充（零伪造）。 */
  run_id: string | null;
  /** Phase 12 白盒透明（ADR-0014）：最近一次 model/fallback——模型卡「已切换」态。
   *  字段缺失（形状不完整）时不记录（零伪造）；后续 model 已切 to_model。 */
  model_fallback: { from_model: string; to_model: string; reason: string } | null;
  /** T8 #138：最近一次 run/interrupted 事件的信息。null = 无中断。
   *  来自事件真值。`step_id` 可为 null 且那是真值：进程在该 run 的首个带步号
   *  事件之前就死了（run/started 不带 step，检测器只能沿用后续事件的 step_id）
   *  ——UI 应说「首个步骤开始前中断」，不要渲染成「第 ? 步」。 */
  run_interrupted: { step_id: number | null; interrupted_seq: number | null; reason: string } | null;
  /** `#312` T4：最近一个 `run/paused` 的折叠结果。null = 无暂停（或已被
   *  `run/resumed` 收起——恢复那一刻它就该消失，因为该逻辑 run 又跑起来了）。
   *
   *  与 `run_interrupted` 是**两个**事实，别合并：中断 = 进程重启打断（终态、
   *  不可恢复），暂停 = 预算到顶（非终态、可被同 run 恢复）。UI 必须分别呈现。 */
  run_paused: RunPausedInfo | null;
  /** Durable protected-fact question and any answer already committed for it. */
  pending_constraint_input: PendingConstraintInputRequest | null;
  /** #1204：`kind == "ask_user"` 的通用提问（对话流内嵌卡片的数据源）。
   *
   *  与 `pending_constraint_input` 是**两个独立事实**（payload 形状不同），分流判据
   *  是 `USER_INPUT_REQUESTED.data.kind`（`ask_user` 走这里，其余含
   *  `protected_fact_conflict` 走上面那个）——两者互不替代。null = 无待回答的提问。 */
  pending_ask_user: PendingAskUserRequest | null;
  /** #1356：`kind == "plan_approval"` 的计划审批请求（对话流内嵌卡片的数据源）。
   *
   *  与 `pending_constraint_input` / `pending_ask_user` 是**三个独立事实**（payload
   *  形状不同），分流判据同是 `USER_INPUT_REQUESTED.data.kind`。null = 无待裁决计划。 */
  pending_plan_approval: PendingPlanApprovalRequest | null;
  /** #220：`run/failed.data` 的失败归因折叠。两个键**互相独立**（`session.end_run` 各自
   *  判空）：`reason` 是机器可读码——已分类故障给 `provider_*`，未分类给异常类型名
   *  （#222 起 reason 在运行期路径上**总有值**），`message` 是随附文案——已分类的供应商
   *  故障与未分类异常都给固定中文句，但上下文超限路径给的是内部英文串，
   *  **不可假定它必然是可读中文**。
   *
   *  缺失即 null，**绝不伪造文案**；取消不算失败归因（取消 ≠ 错误，da394a9）。
   *  失效规则与三态的呈现口径见 `docs/adr/0033-run-failure-attribution-surface.md`。 */
  run_failure: { reason: string | null; message: string | null } | null;
  /** T9 #139：当前 run 的轮次索引（1-based）。来自 RUN_STARTED.data.turn_index。
   *  null = 尚未收到 RUN_STARTED 或字段缺失。UI 可据此显示「第 N 轮」。 */
  turn_index: number | null;
  /** #1429 F6：恢复续轮要继承的轮次号。`run/resumed` 不携带 turn_index，但恢复
   *  沿用**同一逻辑 run**（后端不变量：同一 run 只有一条 run/started）⇒ 该 run 的
   *  轮次号就是 `turn_index` 里的会话镜像。只在 run/resumed 之后、下一次
   *  run/started 或 user/message 之前有效（那两者代表新 run，轮次号由它们自己带）。 */
  resumed_turn_index: number | null;
  /** #537：**最近一个 run** 的 run 作用域 ceiling 回显（run/started.data.budget.run
   *  解析；run/resumed.data.limits.run 在恢复后更新）。null = 该 run 没配 run 预算
   *  （徽标整段不渲染）。失效规则与 `requested_model` 同：新 run/started 重置。 */
  run_budget_ceilings: RunLimitsFacts | null;
  /** #537：**最近一个 run** 的运行中消耗账（派生口径见 `RunBudgetConsumedFacts`；
   *  run/started 重置为零账，run/resumed 不清账——后端恢复保留 consumed）。 */
  run_budget_consumed: RunBudgetConsumedFacts | null;
  /** #226：本轮**请求侧**模型标识（来自 RUN_STARTED.data.model；run/started 是
   *  持久事件 ⇒ 刷新/重放后仍在）。与 `model` 的分工：`model` 是 provider 在
   *  响应里**回显**的名字（`model/completed.data.model`，对方不回显就没有），
   *  本字段是我们**发出去**的那个 `model` 值。仅当"不回显"或"回显 ≠ 请求"时
   *  本字段才提供额外信息——口径见 `docs/adr/0034-request-side-model-identity.md`。
   *  null = 尚未收到 RUN_STARTED，或该 run 未携带（旧版后端）。 */
  requested_model: string | null;
  /** #226 review（两轴共识 P2）：`model` 这个值的**来源 run**——它的写者有四个
   *  （`model/completed` 回显、`model/fallback` 切换、`model/changed` 会话级切换、
   *  重放重建），三者**都不随新 run 失效**，而 `requested_model` 是**每 run 重置**的。
   *  没有这个归属就无法判断两个值能否并排比较：run 1 的回显与 run 2 的请求并排会被
   *  读成"请求了 B 却回显 A（provider 无视请求）"，而 A 其实只是上一轮的值。
   *  null = 该值来自不带 `run_id` 的事件（会话级 `model/changed`）或旧数据。
   *  取值口径见 `docs/adr/0034-request-side-model-identity.md` §2.3。 */
  model_run_id: string | null;
  /** T1（#94）幂等簿记：本会话已应用的持久事件 seq 集合（spec 02 §6.1 at-least-once
   *  去重键）。append-only 共享日志纪律（同 events）：只增不改、跨快照共享引用、
   *  绝不整体替换。null-seq 帧不入册——ephemeral 流式信号（model/delta 等）
   *  按契约永不持久化也永不去重。 */
  seenSeqs: Set<number>;
  /** ADR-0030（#196）§5.2：未投递输入（排队项 + 未生效的 steer），到达顺序。
   *
   *  **事件流是唯一事实**（`message/queued` / `queue/cancelled` / `steer/requested`
   *  / `queue/consumed` / `steer/applied` 逐事件折叠）；`GET /queue` 只做首屏/重连
   *  补齐（`restoreUndeliveredFromQueue`），不维护第二份真相。
   *  空数组 = 队列条不渲染（§5.2：不占位不闪烁）。 */
  undelivered: UndeliveredInput[];
  /** 进度清单（#381 W-27）：`task/plan_updated` 整表覆盖投影（last-wins，W-26 契约）。
   *  数据源仅此事件流（不变量 #22，PRD 长任务 §7.4）；null = 本会话未出现过清单
   *  （与「清空成 []」是两个状态），组件对两者都不渲染、不留空壳。渲染四件套
   *  契约见 PRD §7.5（PlanList）。 */
  plan: PlanItem[] | null;
}

/** 进度清单行（#381 W-27；PRD 长任务 §7.1 五字段，`task/plan_updated.data.items`）。
 *  status 的封闭三态（pending / in_progress / completed）由服务端 handler 硬校验
 *  （PRD §7.2，session/plan.py）；前端类型刻意放宽为 string——投影不改写未知值，
 *  未知状态的渲染容错归 PlanList（票面：双 in_progress 只高亮第一个、不崩）。
 *
 *  #1498 起**定义只有一份**（`tui/src/shared/event-semantics.ts`，与 TUI 同一份
 *  解析函数的返回类型）；这里只转出，不再各写一份同形接口。 */
import type { PlanItem } from '../../tui/src/shared/event-semantics.ts';

export type { PlanItem };

/** ADR-0030 §2 术语表的前端镜像：queue（等下个 run）与 steer（同 run 注入 /
 *  降级投递）两种载体。`kind` 决定投递边界；id 是 queue_id（queue）或
 *  steer_id（steer），供「立即 / 取消 / 编辑」动作定位。 */
export interface UndeliveredInput {
  kind: 'queue' | 'steer';
  id: string;
  content: string;
  seq: number;
  created_at: string;
  /** #825（MM-04）：该条待发送输入带的附图引用（`message/queued` /
   *  `steer/requested` 事件里的同一个字段，形状同 `user/message.data.attachments`）。
   *  「立即 / 编辑」重投递时**原样回传**——不回传等于把这些图静默丢掉
   *  （后端按本请求的 attachments 重建 user/message，不会继承旧项的引用）。
   *  缺省 = 该条本来就没有图，或本项来自 `GET /queue` 补齐（该端点不下发附件，
   *  见报告里的 NEEDS-USER-DECISION）。 */
  attachments?: ImageAttachmentRef[];
}
