# Streaming UI 10k 逻辑节点基准报告（#102，PRD §15.3 验收证据）

> 2026-09-06，T9。可复现脚本：`web/src/lib/streaming.perf.test.ts`（perf 手动车道，`npx vitest run -c vitest.perf.config.ts`）；预算断言入库防回潮。机器：Windows 10.0.26200 x64 / Node 22。

## 逻辑节点定义

执行链 activity（model 段 / tool / reasoning 块）= Conversation 虚拟化与 Inspector Timeline 的真实渲染单元。fixture：5000 轮 × 3 activity（user/message + model burst + reasoning 块 + tool call/result，共 7 事件/轮 + 1 条 `run/started` = 35,001 事件；3 activity/轮 = 15,000 activity 节点）= **15,000 节点 / 35,001 事件**——超出 PRD 10k 验收线 50%，且覆盖 T2/T3 新事件管线（reasoning/started|completed、tool 配对）。

## 实测数字（预算为防回潮护栏，非阈值/SLA）

> 余量口径（#1734 更正；协议见下文「测量协议」节，此处不复制全文）：400 ms 是防回潮**预算**、不是阈值/SLA（出处 `web/src/lib/streaming.perf.test.ts` 断言、提交 `f1aba2c35`）。#1540 终报在 Linux / AMD EPYC 4 vCPU 沙箱（`shell/ia-test-1615`，Node v22.22.1）**按用例自身写法（无预热进程首跑，非协议稳态读数；终报 §4.3）**测得：**无预热进程首跑** 232.1–314.5 ms（暖 234.6 / 270.7 / 261.6 ms，冷 232.1 / 237.2 / 314.5 ms），对 400 ms 预算余量 **1.5–1.7×**（暖跑首跑），含冷跑全部首跑 **1.27–1.72×**（最坏 314.5 ms 时 1.27×，最好 232.1 ms 时 1.72×）；按「测量协议」的**稳态整重放中位**（终报 §6.1；§3.1 稳态表 153.6–161.7 ms、§3.6 暖 151.6 ms）**151.6–161.7 ms**（首跑与稳态是两个量，不混比）。按下文协议口径，首跑单次读数不用于定级，此处仅如实列当前树实测余量。跨机绝对值不可比。

| 指标 | 实测 | 预算 | 备注 |
|---|---|---|---|
| projectHistory 全量重建（35,001 事件 → 15,000 节点） | **203.4ms** | < 400ms（预算，非阈值/SLA） | 历史加载一次性成本；入库时读数（Windows 10.0.26200 x64 / Node 22） |
| applyEvent 尾部追加 @15k 节点 | **5.40µs/事件** | < 10µs | 流式 O(1) 契约；修复前 8.79µs（见下） |
| 重复 seq 全量重放（全命中去重） | **~4ms** | < 100ms | T1 幂等在 10k+ 规模的上界 |
| deriveChain（3 活动轮） | **~1µs/次** | < 0.1ms | 锁 deriveChain 不引入全量扫描 |
| **比例探测器**：每轮重建成本 @5k 轮 vs @1k 轮 | **2.6x**（入库时读数，Windows 10.0.26200 x64 / Node 22） | < 8 | 机器无关 O(N²) 回潮探测；#1540 同夹具复测 **2.09×**（Linux AMD EPYC 4 vCPU 沙箱，终报 §3.1；暖子集 2.22×） |

既有基线（纯 model/delta 流，projection.perf.test.ts 持续守护）：applyEvent @20k = 0.1-0.3µs/事件、projectHistory 20k = 17.2ms。

## 基准发现并修复的真问题（T9 附带产出）

**`withTurnAt` / `locateToolHostTurn` 轮查找 O(turns)**：5000 轮时每事件 8.79µs（健康值 0.1µs）——`findIndex` 线性扫描成为长会话流式热点主导成本。修复：最后一轮 O(1) 快路径（流式与顺序重放的目标几乎总是最后一轮；前提 = turn.step_id 唯一，resolveStep 单调递增设计不变量）。修复后 5.40µs——剩余为 turns 数组 COW 拷贝的 O(turns) 结构性下界（每次事件复制引用数组，React 身份语义所需；对 15k 节点 = ~4µs，比例探测器守住其线性形态）。

> **#1731 更新（2026-12-19）**：`turns` 已改为跨快照共享的可变数组 + `turnsVersion` 信号（ADR-0059）——每事件一次的 `[...state.turns]` COW 拷贝不再存在（`replaceTurnAt` 原地写、新轮 `push`；消费端键为 `turnsVersion`）。同机 A/B（`shell/ia-test-1615`，4 vCPU / Node v22.22.1 / Vitest 5.0.5，协议见「测量协议」节：每 case 新进程、整重放丢 3 取 5、每事件 400 预热 + 200×3 遍只报 pass 2/3；各 3 遍，**热口径**）5,000 轮 canonical 整重放：base `8d35f07af` 合并 15 样本（3 遍×5）中位 **126.06 ms**（轮间中位 124.879；逐遍中位 126.735/123.957/124.879）→ tip `1a0487488` 合并 15 样本中位 **49.69 ms**（轮间中位 49.062；逐遍中位 51.553/48.19/49.062）（-60.6%）；比例探测器 1.65–1.77× → 0.84–1.29×（<8 通过）；400 ms 预算首跑 175.5–186.5 ms → 94.0–107.6 ms（通过）。披露：两树**非交错**（tip 三轮先跑完、base 后跑），且 base 跑在更低负载下（loadavg 1.26–1.60 vs tip 1.65–2.39）⇒ 实测加速比按**保守/低估方向**口径；只报热口径，冷口径未测。与 #1540 §5 的 14.0% 直接成本估算（≈22.2 ms）差额未做因果分离（#1732 已在 base，对差值贡献 0）；每事件尾 delta 路径 3.315→1.105 µs × 35,001 ≈ 116.0→38.7 ms（差 ≈77.4 ms）与整重放差 76.4 ms 同量级互证。读数与口径详见 #1731 PR 正文；本节其余数字为 #1540 时点读数，未回改历史。

## DOM 侧有界性论证（PRD §15.3：10k 节点保持可滚动/响应）

无界 DOM 的四道闸，全部既有机制（历史实测在案）：

1. **Conversation turn 级虚拟化**（@tanstack/react-virtual + measureElement 动态测高）：窗口外 turn 不进 DOM。
2. **Timeline 尾窗 200 行 + 加载更早 500 步长**：20k 事件全量渲染曾实测 359ms → 尾窗后每秒流式 40fps 合帧不再触发全量重渲染（HANDOFF_PERF_FRONTEND P1-4 实测）。
3. **JsonTree 单容器 50 子项渲染预算 + 余量提示**（Inspector raw 面）。
4. **ToolOutputStream 尾窗 8000 字符**（T3）+ ReasoningBlock 前读游标有界加速（T2）。

投影层成本由本基准的预算 + 比例探测器持续守护；浏览器滚动/交互延迟的实测归 T8 Playwright 矩阵（1280/1920 宽度档）与人工 DevTools performance 面板。

## 测量协议（#1540 固化，后续 perf 票一律遵循）

> 来源：#1540 调查终报（2026-12-02/03，基线 `24cf1398`）§1 / §4.1 / §4.2；王浩宇 2026-12-03 裁「四项都按报告建议办」，本票（#1733）把协议写进 perf 车道唯一文档。**本节只固化协议，不改上文的预算余量数字措辞**（数字更正归 #1734）。

不按本协议测量的**单次读数 / 冷首跑不得定级**（不得用来判定快慢、作废/采纳旧数字或排期）：#1540 §4.1 的 **416 ms** 是正常机器上的冷首跑、**1.33–2.76 s** 是重争用机器上的读数，两者都不是「当前树」读数；§4.2 三条实测证明协议不对会给出 30–50% 假读数——同一 35,001 事件重放，进程第一次跑是 **224.7–367.7 ms**，第 7 次之后是 **144.0–190.6 ms**（V8 tier-up 的进程内位置效应）；回指路径首遍中位 **22.14 µs** vs 第二遍 **6.88 µs**（每路径首遍效应）；#1541 的 **1.42×** 偏小正是同进程多 case + 不丢预热的产物，更正为 **1.86×**（口径：每节点成本比，不是墙钟比）。

| 要素 | 规定 |
|---|---|
| 每 case 独占进程 | 一个 case 一个全新进程：`pnpm exec vitest run -c vitest.perf.config.ts -t '<转义标题>$' --maxWorkers=1 --no-file-parallelism --reporter=verbose`（锚 `$` 只命中该 case；输出里该 case 一条 `✓`/`×`、其余 skipped 即命中）；不共享进程跑多 case。`-t` 是**正则**不是子串：标题里的 `+ . ( ) [ ] ? *` 等须按正则字面量转义（实测 `N=200 中位数 ≤ 基线 +20%` 不转义 0 命中、写 `\+20%` 才命中）。别拿 `vitest list -t` 当命中判据——实测 `vitest list -t 'TimelineTab'` 只列模板字面标题 `N=${n} 中位数 ≤ 基线 +20%`，按该 case 渲染后的标题（`N=200 中位数 ≤ 基线 +20%`）去 `-t` 匹配是 0 行输出 |
| 整重放（whole replay） | 先**丢弃 3 次**预热，再取 **5 样本**（丢 3 取 5）；样本为整段 `projectHistory` 墙钟 ms |
| 每事件路径 | 先**预热 400 次**再取 **200 样本**，每路径跑 **3 遍**；**pass 1 单独标注不报**，只报 **pass 2/3** |
| 判定统计量 | 用**中位**与**轮间中位**（各遍中位数的中位），不用单次读数；报告同时标样本数与 pass 号 |
| p95 | 用**顺序统计量** `sorted[int(round(0.95*(n-1)))]`，不插值；**只在同 n 之间比较**（n 不同不横向比） |
| 冷 / 热 | **冷** = 每个新进程前 `sync; echo 3 > /proc/sys/vm/drop_caches`（`sudo -n`，读回 `DROP_OK`）；**热** = 不丢 cache。两者都是全新进程（冷热只在各自口径内比，不互比绝对值） |
| 夹具与哈希 | 夹具 = `web/src/lib/streaming.perf.test.ts` 的 `turnEvents` / `buildFixture`（5,000 轮 × 7 事件 = 35,001 事件 / 15,000 activity）；#1540 终报按整文件 blob `ce0c3356a8b4729b9bce490b140a6f13eb5c08a7` 逐轮 `git hash-object` 校验；本票（#1733）只改该文件的断言接线（`perfGuard`），夹具函数逐字符未动，新整文件 blob 为 `2dfa2c423f9e5e11c2f2b491cd43d6c5d9d54e1e` |
| 计时原语与负载 | Node `performance.now()`；每 run 记 `/proc/loadavg`，报告标机器 / Node / Vitest 版本 / worker 数 |
| CI 判定口径（#1733） | nightly `perf` job 设 `PERF_CI_MODE=1`：**只判机器无关判据**（比例探测器 <8 及同类相对量、正确性断言）；一切绝对计时预算（`expectAbsoluteBudget` 全部调用：400 ms、1000 ms、200 ms、100 ms、50 ms、0.1 ms、50 µs、10 µs、Timeline 基线 ×1.2）**只记录不判定**（日志 `PERF_CI_ABSOLUTE` + `artifacts/perf-absolutes.jsonl`）。本地 `pnpm test:perf` 不设该 env，绝对断言照常硬判。**nightly 的 JSONL 是粗诊断记录、不是按本协议测的读数**（整条车道一次进程跑完，且每条只有单次读数，无样本数 / pass 号 / 机器元数据）⇒ 不得用作定级或改判依据；绝对值要改判须先按本节协议另测，并以多晚按协议实测的分布为前置证据另行决策 |
