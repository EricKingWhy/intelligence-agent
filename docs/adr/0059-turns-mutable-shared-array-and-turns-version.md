# ADR-0059: `turns` 可变共享数组与 `turnsVersion`

- **Status**: Proposed（待用户批准）
- **Date**: 2026-12-19
- **Amends**: ADR-0037 D2（`turns` 的「有自己的引用变化」结论由本 ADR 的 `turnsVersion` 取代；`eventsVersion` 仍不度量 turns）
- **Related**: ADR-0037（`events` + `eventsVersion` 先例：D1/D2/D3/D5.5）；ADR-0016 §2（COW 纪律例外的来源）；#1540（调查终报 §5/§8 草稿 1）；#1731（本决策的实施票）；#1732（`turnIndexByStep` 侧索引共享契约）
- **Scope**: 仅渲染层投影（`web/src/lib/projection.ts`、`web/src/types.ts` 与消费端 memo/effect 键）；不改 `Turn` 形状、不改事件词汇、不改持久化/JSONL。

## Context

### 1. 每事件一次 `[...state.turns]` 的结构成本

`projectHistory` 在 5,000 轮 / 35,001 事件 / 15,000 activity 夹具上中位 151.6–161.7 ms（#1540 Linux 沙箱）。#1540 终报 §5 把超线性拆开：每事件一次的 `[...state.turns]` 拷贝在 5,000 轮处占直接成本 **14.0%**（87.5M 元素拷贝 ≈22.2 ms，`replaceTurnAt` 75.0M + 新轮追加 12.5M），且是 GC（占整段重放约 11.6%）的主要触发源。

当前 main 的拷贝点在 `projection.ts`：

- `replaceTurnAt`：`const turns = [...state.turns]; turns[idx] = turn; state.turns = turns;`——每事件经 `withTurnAt` 走此路。
- `withTurnAt` 新轮追加：`state.turns = [...state.turns, turn];`。
- `applySupersedeShadow` 的 `state.turns.map(...)` 与 `finalizeRun` 的 `const turns = [...state.turns]` 后条件回写——**不是每事件路径**（前者仅 `MESSAGE_SUPERSEDED` 且区间非空，后者仅 run 终态事件），#1731 定版**不纳入**拷贝点清零，保持原实现。

### 2. `events` 已有先例，`turns` 没有

ADR-0037 已把 `events` 改成 append-only 共享数组 + `eventsVersion`（初值 0；每次 push 成功 +1；去重短路不加；quarantine 分支也 push 故 +1）。其 D2 明文写「**不**度量 turns / tools / compactions 的变化。那几类本来就有自己的引用变化，不需要 eventsVersion」——本 ADR 把 `turns` 也纳入同一机制，因此需要把 D2 的旧边界改写成新边界（`eventsVersion` 仍不管 turns；`turnsVersion` 只管 turns）。

`turns` 此前是数组引用每次提交都换新的 COW 数组（`replaceTurnAt` 整数组浅拷贝），渲染层因此用 `turns` 引用作为「turns 变了」的信号。改成共享可变数组后，数组引用恒定——若消费端仍以 `turns` 引用为 memo/effect 键，将**永不重算**（陈旧渲染，不抛异常，测试可能全绿）。这与 ADR-0037 D3/D5.5 描述的失效形态相同。

### 3. 与 #1732 `turnIndexByStep` 的交互

#1732 已引入跨快照共享的 `turnIndexByStep: Map<number, number>`（append-only、已有条目绝不改写、`fn` 成功后仅 `!has(step)` 首写登记、越界/step 失配按未登记建新轮且不写回）。`turns` 改为可变共享数组后：

- `replaceTurnAt` 原地替换元素：下标与长度不变，索引位置语义不变；
- 新轮 `push`：新轮下标 = 旧长度，仍 append-only、不重排、不删除；
- 但旧快照共享已增长 Map **且**共享 turns 数组时，旧快照会看到后续追加的轮与原地替换（写穿），不再有「本快照越界」这回事；`withTurnAt` 的越界/失配护栏只在 turns 数组与 Map **分叉**时发生（`finalizeRun` / `applySupersedeShadow` 的整体 reassign 会产生这种分叉）。

## Decision

### D1. `turns` 改为跨快照共享的可变数组（元素原地替换 / 追加）

- `replaceTurnAt`：`state.turns[idx] = turn;`（不再 `[...state.turns]` 拷贝）；
- `withTurnAt` 新轮追加：`state.turns.push(turn);`（不再 `[...state.turns, turn]`）；
- 数组只追加与原地替换，**不删除、不重排**（`applySupersedeShadow` 只改 `superseded` 标记，`finalizeRun` 只换元素引用）；
- **元素引用稳定**仍成立：未触及的 turn 对象引用不变（`React.memo(TurnView)` 的前提）；被触及的轮以克隆对象原地替换该下标；
- **数组引用语义**定版为「可变共享数组 + 版本号信号」：数组引用跨 state 恒定，不再作为「turns 变了」的信号。

### D2. 新增 `turnsVersion: number`，作为「turns 写入次数」的唯一精确信号

**确切语义（写死，后续不得扩大解释）**：

- 初值 `0`——`initConversation` 与 `projectHistory` 产物都是 `0`；
- 每次**改写共享 `turns` 数组**的写入 +1（按「是否真的执行写入」判定，与 ADR-0037 D2 同纪律）：
  - `replaceTurnAt` 原地替换一次 → +1（`withTurnAt` 原地替换路径，以及直接调用它的 `projectMemoryRecalled` / `projectRunStarted`，与经 `attachArtifactToTool` 的 `ARTIFACT_CREATED` / `ARTIFACT_EXTERNALIZED`）；
  - `withTurnAt` 新轮 `push` 一次 → +1；
  - `applySupersedeShadow` 整体 reassign：**确有** turn 从非 superseded 变 superseded → +1；无 turn 需要改写时**不重赋值、不递增**（数组引用保持恒定）；
  - `finalizeRun` 整体 reassign：**确有** turn 被 settle（`changed`）→ +1；无变化不递增；
- **不改写共享 `turns` 数组的路径不递增**：重复 seq 去重短路（`return state`）、不经 `withTurnAt` / `replaceTurnAt` 的事件（如 `session/resumed`、不带 `run_id`/`turn_index` 的 `run/started`）、quarantine 分支（只动 `events` / `unknown_events`，对应 `eventsVersion` +1 而 `turnsVersion` 不变）；
- **回调内提前 return 仍计一次 +1**：`withTurnAt` 三条路径在 `fn(turn)` 返回后无条件写回/追加（`projectToolResult` / `projectToolOutputDelta` 的 `toolIdx === -1`、`projectToolCall` 去重分支、delegation 去重分支等回调 no-op 仍触发一次 `replaceTurnAt`/`push` ⇒ +1）。`turnsVersion` 是「turns 写入次数」的精确信号，不是「turn 内容是否逐字段变化」的深度比较——消费者只需在它变化时重算（多算一次无害，少算一次才是陈旧渲染）；
- 它**只**度量 turns 的写入次数；**不是**通用脏标记；不度量 `events` / `tools` / `compactions`（`events` 归 `eventsVersion`）；不替代 `step_id` / `seq` / `turnIndexByStep`；
- 纯渲染层投影实现细节：**不进** SessionEvent、**不进** JSONL、不参与 resume / replay / fork 的对账；
- 与 `eventsVersion` 独立：每个合法非去重事件都 +1 `eventsVersion`（ADR-0037 D2），而 `turnsVersion` 只随 turns 写入 +1——例如 `memory/recalled` 同时 +eventsVersion 与 +turnsVersion（经 `replaceTurnAt`）；`session/resumed` 只 +eventsVersion；带 `run_id`/`turn_index` 的 `run/started` 也同时 +eventsVersion 与 +turnsVersion（经 `replaceTurnAt`）；两者也可能都不递增（去重短路 `return state`）。

### D3. 消费端契约：需要「turns 变更后重算」的 memo/effect 依赖 `turnsVersion`，不依赖 `turns` 引用

`React.memo` / `useMemo` 比较的是引用相等。`turns` 引用恒定后，以 `turns` 为依赖的派生永不重算。消费端依赖键改为 `turnsVersion`（可同时保留 `turns` 以覆盖换会话时「新数组、版本号可能相同」的情形，如 `Conversation.tsx` 的 `[turns, turnsVersion]`）。

依赖逐处审计清单见 #1731 PR 正文；判定为「不改但给理由」的消费面包括：依赖整个 `conversation`（每次投影顶层浅克隆换引用）的 memo / effect、渲染期直接读取 `conversation.turns` 的表达式、缓存旧 state 的 `useSession.conversationRef` / 合帧累积器（每帧 `applyEvent` 返回新顶层对象，`setConversation({ ...conv })` 照常触发提交）。

### D4. 两处排除路径的边界：`applySupersedeShadow` 与 `finalizeRun` 保持整体 reassign

这两处不是每事件路径，按 #1731 票面前置判定不纳入拷贝点清零：

- 保持 `state.turns = ...` 整体 reassign 原实现，不改成原地写；
- 它们**确有变更**时同样 +1 `turnsVersion`（消费者按版本号重算）；无变化时（`finalizeRun` 的 `changed === false`、`applySupersedeShadow` 无 turn 需要改写）**不重赋值、不递增**——数组引用保持恒定；
- 边界：整体 reassign 后新 state 与旧快照的 `turns` 数组**分叉**——旧快照看不到这两类改写（与其他路径的写穿不同）。这是刻意保留的原语义，#1731 不扩大范围改动它们。

### D5. 与 #1732 `turnIndexByStep` 的组合语义

- `replaceTurnAt` 原地替换不改下标与长度 → 索引指向位置不变；
- 新轮 `push` 后下标 = 旧长度，仍 append-only；索引登记时序不变（`fn(turn)` 成功后、仅 `!has(step)` 时首写）；
- `fn(turn)` 在写 turns 数组**之前**执行（先写会污染共享数组且抛错后无法回滚）；投影分支抛错时 turns 数组不被写入、**不递增** `turnsVersion`、不登记索引；
- 旧快照共享已增长 Map 且共享可变 turns 数组时：旧快照看到共享数组的最新内容（写穿）与共享 Map 的登记，尾部/非尾回指都原地替换共享数组元素（不新增轮）；越界/step 失配护栏仅在 turns 数组与 Map 分叉时可触发（由 `finalizeRun` 的整体 reassign 产生），且仍不写回共享 Map。

## Alternatives considered

| 方案 | 否决理由 |
|---|---|
| 保留 `[...state.turns]` 每事件拷贝，只优化别处 | 5,000 轮处 14.0% 直接成本 + GC 主要触发源不消；与 #1540 草稿 1 目标相悖 |
| 用 `turns.length` 当版本号 | 语义不封闭：原地替换（delta、工具结果、artifact 附着、recall 等）不改长度；长度不变而内容变 ⇒ 陈旧渲染。ADR-0037 §2(b) 同一论证 |
| 只靠 `eventsVersion` 当 turns 变更信号 | `eventsVersion` 每事件都 +1（含去重外的所有事件），比 turns 变更频得多；且 `eventsVersion` 的语义边界（ADR-0037 D2）不度量 turns。独立 `turnsVersion` 才精确 |
| 把 `applySupersedeShadow` / `finalizeRun` 也改原地写 | 不是每事件路径（不消每事件成本），扩大 #1731 范围且改动既有 supersede/finalize 语义；留后续票 |
| 把 `turns` 改成 immutable 持久化数据结构 | 过度设计，与仓库既有浅拷贝 COW 风格和 React 渲染契约不符 |

## Consequences

- `ConversationState` 新增必填字段 `turnsVersion`；所有构造 `ConversationState` 字面量的地方（`initConversation`、测试夹具）需要带上它；
- 消费端以 `turnsVersion` 为键的 memo/effect 在每次 turns 写入时重算（含回调内 no-op 的一次 +1，属无害多算），行为与旧「turns 引用变化」等价；不经 `withTurnAt`/`replaceTurnAt` 的事件不再让以 `turns` 为键的派生重算（比旧实现更省）；
- 旧快照的 `turns` 内容会被后续事件写穿（同 `events`），任何缓存旧 state 并期望其 turns 冻结的代码需要先拷贝（审计清单入 #1731 PR）；
- `applySupersedeShadow` / `finalizeRun` 仍整体 reassign，与写穿路径存在边界差异（D4）；
- `events` 与 `turns` 两套版本号独立：#1731 后 `eventsVersion` 的语义保持 ADR-0037 D2 不变，仅补充「turns 有独立 `turnsVersion`」。
