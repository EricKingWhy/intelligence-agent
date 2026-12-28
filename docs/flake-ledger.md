# Flake 台账（flaky 测试的唯一登记处）

> 归属：issue **#1338 改动 2**。规则正文（死规矩）落在 `docs/agents/verification.md` §4.1；
> 本文件是**数据**：每一条 flaky 用例在这里登记一次，准入判据 F1–F5 缺一不放行。
>
> 与本文件互补的票：**#1292**（e2e 既有红跟踪票）。#1292 的条目在本台账建成后**可迁移**进来，
> 迁移时按 F1–F5 补齐证据；两票互相引用。

---

## 0. 用途

一条测试**偶发红**时，人的默认反应是「复跑一下」——复跑转绿就当作没发生。
这个习惯是错的：它既掩盖了真 bug，也把 flake 永久留在必需路径上反复消耗每一张票的时间。

本台账把这件事变成**可核对的登记**：flake 必须具名、带签名、带读数、带机械证明，
然后才允许从「阻塞合并」降级为「只进 nightly」。**没有登记就不是 flake**——
未登记的偶发红按真 bug 处理。

---

## 1. 准入标准 F1–F5（逐字取自 #1338，缺一不放行，不许合并）

| 编号 | 判据 |
| --- | --- |
| **F1** | 逐条**具名** + 失败签名 + 触发命令 + 树 SHA，**读数落盘**。 |
| **F2** | **同树**隔离重跑 **≥2 次全绿**，读数落盘。 |
| **F3** | `git diff` 与失败 spec **零文件交集**（机械证明）。 |
| **F4** | **基线对照**——基线同签名红 ⇒ 走「既有红」waive + 开票，**不是 flake**。 |
| **F5** | **首次即登记**；同签名累计 **≥2 次**未修 ⇒ **移出必需路径**、开票指派 owner。 |

关于 F5 的「移出必需路径」载体（#1338 原文）：

> 在台账登记 + `verification.md` 车道清单标注该用例走 nightly，由执行器在**台账 PR 里一并改**。

`gate-nightly.yml` 已覆盖全量测试，**本票不改该工作流**；「移出必需路径」只是把该用例从
**PR 必需路径**上摘下来，nightly 仍会跑它。

---

## 2. 必须按真 bug 立案的情形（不是 flake）

出现下列任一情形，**不得**登记为 flake：

1. 同签名**同树 3 次内再现 ≥2 次**；
2. **隔离重跑仍红**；
3. 失败落在 **PR 改动文件**上；
4. **数据丢失 / 权限安全 / 数值钉死断言**类失败；
5. **缺 F1/F2 证据**（没有落盘读数、没有同树重跑记录）。

第 5 条最常被忽略：**「我觉得它是 flake」不是证据**。

---

## 3. 两条死规矩（权威正文见 `docs/agents/verification.md` §4.1）

1. **已登记 flake 不阻塞合并，只进 nightly**（nightly 已覆盖全量，`gate-nightly.yml` 不改）。
2. **「复跑转绿」四字不许作为唯一归因**。#1298 的 5 条正是因此被复核打回——
   复跑转绿只能说明「这次没复现」，说明不了「这不是本次改动引入的」；
   归因必须落在 F1–F5 的证据上。

---

## 4. 成熟产品依据

Kubernetes SIG Testing 的 flaky-tests 政策：**零容忍 + 隔离（quarantine）+ 禁止自动重试**。

<https://github.com/kubernetes/community/blob/master/contributors/devel/sig-testing/flaky-tests.md>

本仓 `web/playwright.config.ts` 保持**无 retries**，与 K8s 同款口径一致（#1338「不做事项」）。

---

## 5. 格式示例（**FORMAT EXAMPLE**，不是已准入的登记）

> ⚠ 下面这条是**格式示例**，取自真实历史事故，但**证据链不完整**。
> 它示范字段怎么写，**不构成准入**：F1–F5 全部以落盘读数补齐之前，它不能算 flake。

### 示例：vitest `StepDetail.window.test.tsx` 超时（B-29）

- **F1 具名 / 签名 / 触发命令 / 树 SHA**
  - 名称：`web/src/components/StepDetail.window.test.tsx`（B-29 已知 flake）
  - 失败签名：**恰好 1 例**超时，约 **6224ms**；跨次运行**非确定性**
    （同一次运行里其余用例全绿，下一次可能整轮全绿）
  - 触发命令（`web/`）：`node node_modules/vitest/vitest.mjs run src`
  - 树 SHA：`docs/agents/verification.md` §2 ⑭ 记录的读数为
    `HEAD=65f8d1f0a455 / tree=3cbc12dd63f2`；但两次结果不同的运行只被描述为
    「同一类干净树」，**两次运行各自的 SHA 未被逐次钉死** ⇒ **此处不完整**
  - 读数落盘：**只有 `verification.md` §2 ⑭ 的散文记录**（血证 ②），**没有原始日志文件**
    ⇒ **此处不完整**
- **F2 同树隔离重跑 ≥2 次全绿**
  - 历史记录：同类干净树两次读数 —— 运行 A：67 文件 1067 例，**1 例超时**；
    运行 B：67 文件 1067 例，**全绿**。
  - ⇒ 只有 **1 次**绿，**F2 未满足**（要求同树 ≥2 次全绿且读数落盘）
- **F3 `git diff` 与失败 spec 零文件交集**
  - 历史记录给出的是**结论**（「前端红结构上无法归因到本次改动」），**未留 `git diff` 机械证明**
    ⇒ **此处不完整**
- **F4 基线对照**
  - 历史记录**未做**基线同签名对照 ⇒ **此处不完整**
- **F5 首次即登记 / 累计 ≥2 次未修则移出必需路径 + 开票**
  - 历史上只在 `verification.md` 里被记为 B-29 已知 flake，**未进本台账、未开票指派 owner**
    ⇒ **此处不完整**
- **状态**：**FORMAT EXAMPLE**（未准入）。真要登记，必须把 F1–F5 全部补齐、读数落盘后方可计入。

---

## 6. 空白模板（复制后逐项填写；缺项即不许合并）

```markdown
### <用例 id / 路径>（<票号或别名>）

- **F1 具名 / 签名 / 触发命令 / 树 SHA**
  - 名称：
  - 失败签名（精确到「哪一例、什么断言/超时、多少 ms、出现频次」）：
  - 触发命令（含 cwd）：
  - 树 SHA（`git rev-parse HEAD` + `git rev-parse HEAD^{tree}`）：
  - 读数落盘位置（原始日志路径，入库或可复核的绝对路径）：
- **F2 同树隔离重跑 ≥2 次全绿**
  - 第 1 次：<结果>（日志：<路径>）
  - 第 2 次：<结果>（日志：<路径>）
- **F3 机械证明**
  - `git diff --name-status <base>..<tip>` 输出：
  - 与失败 spec 的交集：**空**（逐行核对：<粘贴命令与输出>）
- **F4 基线对照**
  - 基线树：<sha>；同签名红？<是/否>；读数：<路径>
  - 若为「是」⇒ 本条目改为**既有红 waive + 开票**，不登记为 flake
- **F5 登记与 owner**
  - 首次观测日期：
  - 累计同签名次数：
  - 是否已移出必需路径（`verification.md` 车道清单标注 nightly）：
  - 指派 owner / 跟踪票：
- **状态**：<已准入 / 待补证据 / 已移出必需路径>
```

---

## 7. 既有红观测记录（**不是 flake 登记**）

> 本节的条目**不构成准入**：§7.1 / §7.2 / §7.3 是 F4 判为「基线同签名红」的观测，按 §2 第 1 条应走
> 「既有红 waive + 开票」，而**开票不在执行器权限内**（#1500 任务书第 3 步：开票走双路票面审查）。
> 放在这里只为把读数落盘、让协调员按 F1–F5 的形状接手；**不得**把本节读成「已登记 flake、
> 可放上必需路径」。§7.1（`design-tokens.spec.ts`）与 §7.4（`j-scroll.spec.ts`）不在 PR 车道
> （`docs/agents/e2e_scope_map.tsv` 未收）；§7.2（`s-memories.spec.ts`）自 #1706 起已在映射表内
> （见该条）。例外：§7.4（F4=否、非基线同签名红，按 #1741 票面落 §7 观测）不适用「F4 判为
> 基线同签名红」一句与下方 `~/1500-evidence/` 口径；§7.3（pytest 节点，F4=是）不适用下方
> `~/1500-evidence/` 口径——其读数落 `~/workspace/ticket-1656/`（见该条 F1）。各自条目内写明。
> **读数与探针落盘位置**：§7.1–§7.2 的 `~/1500-evidence/`（在协作机 home 下，**不入库**）—— 原始 JSON
> `e2e-base-1500.json` / `1500-e2e-full2.json`、隔离复跑 `iso-1500.log` / `iso2.log`、
> 探针 `1500-probe.log` + `1500-probe.spec.ts`（Probe A/B 各 6 次）、
> 截图 `probe-smem-z.png`。正文提到的路径都指这个目录。§7.3 的读数落 `~/workspace/ticket-1656/`、
> §7.4 的读数落盘位置是 `~/workspace/ticket-1741/logs/`（各见该条 F1）。

### 7.1 `web/e2e/design-tokens.spec.ts:68`（焦点环宽度量到 3px）

- **F1 名称 / 签名 / 触发命令 / 树**
  - 名称：`design-tokens.spec.ts` → `#1364 截图：accent 链接 + focus ring（dark/light）`（`:68`）的焦点环断言（修复前 `:127`，修复后 `:134`）。
  - 签名：`expect(ring.width).toBe('2px')` 实得 `"3px"`，同一次失败里 `outline-color` 与
    `--focus-ring` 都正确（`[dark] focus ring = 3px solid rgb(154, 139, 255)`）；**非确定性**。
  - 触发命令（`web/`）：`node node_modules/@playwright/test/cli.js test design-tokens.spec.ts --workers=2`
  - 树：`a5250089f`（tree `5c8ca801`）与旧绿 nightly 树 `e9a259f7`（tree `8843b789`）。
  - 读数：基线全量 2026-11-18T02:25Z 红 1 次；同树隔离复跑 6 次红 1 次
    （`~/1500-evidence/iso2.log` 段 D：run 3 红，其余 6 passed）；旧树 `e9a259f7` 3 次复跑
    **3 次全红**（`~/1500-evidence/iso-1500.log` 段 C）。
- **根因（机械，不是猜测）**：`web/src/index.css:592–598` 的
  `@media (prefers-reduced-motion: reduce)` 给 `*` 加 `transition-duration: 0.01ms !important`，
  而 `transition-property` 初始值就是 `all` ⇒ `outline-width` / `outline-offset` / `outline-color`
  从聚焦前的值开始过渡。页内 rAF 时间线（`~/1500-evidence/1500-probe.log` Probe A，6 次重放）：
  **5/6 次首帧（t=4~21ms）读到 `w:"3px", off:"0px"`**（第 5 次首帧 t=19ms 已是 `2px/2px`）；
  其中 **4 次**（第 1、2、4、6 次）首帧同帧挂着 `outline-*:running` 过渡，第 3 次首帧（t=4ms）
  过渡尚未注册、第二帧（t≈23ms）才出现。**各次最迟在 t≈44ms 收敛到 `w:"2px", off:"2px"` 且
  无过渡**（收敛帧：第 1/2/4/6 次为第二帧 t=33~41ms，第 3 次为第三帧 t=44ms，第 5 次首帧
  t=19ms 即已收敛 —— 不是「第二帧起恒为 2px」）。
  spec 在**首帧**取 `getComputedStyle` ⇒ 读到过渡起点。产品的稳态值确实是 2px
  （`:focus-visible { outline: 2px solid var(--focus-ring) }`）。
- **F2 同树隔离重跑**：tree `5c8ca801` 上 6 次里 5 次全绿（每次 6 passed）⇒ 有 ≥2 次全绿读数，
  但**同签名在同树再现 2 次**（基线 + 第 3 次复跑）⇒ 按 §2 第 1 条**不得**登记为 flake。
- **F3 零文件交集**：`git diff --name-only a5250089f..cc4cee6aa`（**钉住实测时点的分支 tip
  `cc4cee6aa`**；此前写作「8 个文件」是 `2ad973f32` 时点的数）实查 **13 个文件**，逐名：
  `.github/workflows/e2e-smoke.yml`、`docs/agents/e2e_scope_map.tsv`、
  `docs/agents/verification.md`、`docs/flake-ledger.md`、`docs/gate/35643a797….json`、
  `docs/gate/dfc8f9ffe….json`、`docs/gate/f453bfd71….json`、
  `docs/review_ledger.d/t1500-e2e-scope-expansion-mechanical.tsv`、
  `docs/review_ledger.d/t1500-r1-fix-mechanical.tsv`、
  `docs/review_ledger.d/t1500-r1-pin-mechanical.tsv`、`scripts/e2e_scope.py`、`scripts/gate0.py`、
  `tests/tooling/test_e2e_scope.py`。与 `web/e2e/design-tokens.spec.ts` 及
  `web/src/index.css` **交集为空**。其后的收据提交只加 `docs/gate/*.json`，不改变零交集结论。
- **F4 基线对照**：**同签名红**（旧树 3/3、当前树 2/7）⇒ 这是**既有红**，不是本分支引入。
- **F5 处置（历史记录，已由 #1740 关闭）**：开票时未开票（执行器无开票授权）；该 spec 未进 PR 车道，故不阻塞任何 PR。
  建议：修 spec 的采样时机（等 `transitionend` / `expect.poll` 到 2px），**不要**改断言值、
  也不要动 `prefers-reduced-motion` 块（那是无障碍必需项）。
- **2026-12-21 关闭（#1740）**
  - **修法**：`web/e2e/design-tokens.spec.ts` 在焦点环 `getComputedStyle` 采样前加
    `expect.poll(() => target.evaluate(el => getComputedStyle(el).outlineWidth)).toBe('2px')`
    （dark/light 同循环覆盖）；原 `ring.line` / `ring.width` / `tokenRing` / `ring.color` 四断言
    全部保留、未放宽，未动 `prefers-reduced-motion` 块与产品 CSS，未加 retries。
  - **读数**：两视口（chromium-1280 + chromium-1920、`--workers=2`）连续 **6 轮全绿**
    （每轮 6 passed，6/6 轮 RC=0；树 `bd58b637a` / tree `943bf0658`）；
    日志 `~/workspace/ticket-1740/e2e-tip-6rounds.log`。
  - **确定性变异红证**：产品 `:focus-visible` outline 临时改 `3px`（1 项变异）后，poll 版
    两视口该用例均红（2 failed / 4 passed），红断言为 poll 的
    `dark 焦点环宽度应收敛到 2px`（`Expected: "2px" / Received: "3px"`，tip `:119`），
    其余用例与断言保持；日志 `~/workspace/ticket-1740/mutation-3px.log`，变异已还原。
  - 证据汇总：`~/workspace/ticket-1740/evidence-runs.md`、`~/workspace/ticket-1740/executor-report-phase1.md`。

### 7.2 `web/e2e/s-memories.spec.ts:309`（关掉命令面板后 `.palette-input` 仍在）

- **F1 名称 / 签名 / 触发命令 / 树**
  - 名称：`s-memories.spec.ts` → `focus: selecting an already open panel does not leak its opener to the next panel`（`:309`，失败断言在 `:328`）。
  - 签名：`expect(page.locator('.palette-input')).toHaveCount(0)` 实得 **1**（命令面板没关）。
  - 触发命令（`web/`）：`node node_modules/@playwright/test/cli.js test s-memories.spec.ts --workers=1 --project=chromium-1920`
  - 树：`a5250089f`（tree `5c8ca801`）。
  - 读数：整文件 3 次里红 2 次（每次 `29 passed / 1 failed`，`~/1500-evidence/iso-1500.log` 段 A）；
    单用例 6 次里红 1 次（同文件段 B）；`~/1500-evidence/iso2.log` 段 E 单用例 6 次里红 1 次。
    早期两次「整页卡住」探针（12 次里 4 次、14 次里第 2 次）**过程日志未落盘**，故只当过程观察；
    可复现的机械证据是下面 Probe B 的 6 次重放。
- **根因（机械，指向产品面）**：`.palette-content` 与 `.memory-panel` **同为 `position: fixed; z-index: 51`**，
  且都是 Radix portal 追加到 `body`；记忆面板的 portal 更晚建立 ⇒ **记忆面板盖在命令面板上**。
  页内实测（`~/1500-evidence/1500-probe.log` Probe B，6 次重放）：
  `document.elementFromPoint(命令项中心)` **6/6 次**恒为 `DIV.project-dialog-head`（记忆面板头部）；
  不加 `force` 的真实点击 **6/6 次被 2s 超时拦下**，此后 `.palette-input` 仍为 1（面板没关）。
  spec 用 `page.locator('.palette-item').click({ force: true })` ⇒ 点击被派发给覆盖元素，
  命令面板的 `onClick` 不触发、面板不关 —— 卡住与否取决于命中测试的时序竞争。
- **F2/F4**：同签名同树再现（2/3 整文件）⇒ §2 第 1 条排除 flake；且基线树即红 ⇒ 既有红。
- **F3 零文件交集**：同上（`a5250089f..cc4cee6aa` 的 13 个文件均与该 spec、与 `App.tsx` /
  `CommandPalette.tsx` 零交集；其后的收据提交只加 `docs/gate/*.json`，不改变该结论）。
- **F5 处置（以下为 #1706 修复前的历史记录）**：**按 #1500 任务书第 3 步「隔离证据指向真产品缺陷
  ⇒ 停下报协调员、不许自己开票」处理**：未开票、未登记为 flake；该 spec 已从 PR 车道映射表排除
  （见 §7.2 的 `e2e_scope_map.tsv` 说明）。
  建议方向（留给协调员/后续票）：命令面板与记忆面板同时打开时的层级/互斥（打开面板时关闭面板，
  或给命令面板更高层级），并去掉 spec 里的 `force: true`（它掩盖了「用户点不到」这一事实）。
  > 上面这段记录了**当时的**处置与建议；其中「已从 PR 车道排除」「建议去掉 `force: true`」
  > 两条在 #1706 之后都不成立，现状见下一条。
- **2026-11-21 关闭（#1706）**
  - **根因（两层）**：① DOM 顺序——`.palette-content` 与 `.memory-panel` 同为 fixed/51，Radix
    portal 都 append 到 body，退出动画（`--dur-out` 150ms）未结束时重开使 `Presence` 复用旧节点
    ⇒ 命令面板仍排在记忆面板之前；② Radix `DismissableLayer` 按**图层注册顺序**（插入序 Set）
    判顶层 ⇒ 旧节点让记忆面板仍被视为顶层模态，把「点在命令面板里」判成 outside 而**关掉自己**。
  - **修法**：`CommandPalette` 按打开周期重挂载（换 `Dialog.Root` key，节点重新 append、图层
    重新入栈）；仅本组件的 Overlay/Content 加修饰类抬到 52/53（裸 `.palette-overlay` 被全仓
    13+ 处 Dialog 共用，不动其数值——#203）。
  - **`force: true` 已删除**（`s-memories.spec.ts` 的 `:309` 用例改为真实点击）。
  - **`s-memories.spec.ts` 已进 PR 车道映射表**（`docs/agents/e2e_scope_map.tsv` 新增
    `CommandPalette.tsx` 与 `s-memories.spec.ts` 两行，撤销排除项 e.）。
  - **读数**：`:309` 单跑 **6/6** 通过；`s-memories.spec.ts` 两视口（chromium-1280 + 1920、
    `--workers=2`）**40/40** 通过。
  - **base 反向对照**（产品代码回退到 `d554cbf28`）：三条缺陷时序用例 **4/4 红**——
    AC1① 命中 `DIV.project-dialog-head`、AC1② `.palette-input` 计数 1≠0、
    AC1③ 与 AC4③ 面板被自关（`element(s) not found`）。
    读数：`~/workspace/ticket-takeover-drafts/evidence-1706/spec-defect-timing-*.log`。

---

### 7.3 `tests/live_gate/test_live_gate_runner.py` 五条节点（teardown 卫生失败）

- **F1 名称 / 签名 / 触发命令 / 树**
  - 名称（五条，都在同一文件、同一 blob）：`test_stub_scenario_is_a_seam_and_forbids_pass`（A）、
    `test_run_failure_keeps_running_the_remaining_attempts`（B）、
    `test_three_passes_produce_pass_and_evidence_under_out_dir`（C）、
    `test_injected_failure_caps_verdict_at_fail_and_keeps_other_attempts`（D）、
    `test_host_paths_are_redacted_and_traces_still_validate`（E）。
  - 签名：`attempts` 列表**某一次 attempt** 的判定为 FAIL 而期望 PASS ——
    `At index <N> diff: <Verdict.FAIL: 'FAIL'> != <Verdict.PASS: 'PASS'>`（A/B/D），
    或总判定 `assert <Verdict.FAIL: 'FAIL'> is <Verdict.PASS: 'PASS'>`（C，`:214`），
    或 `assert ['sandbox_deleted'] in ([], ['worktree_clean'])`（E，`:502`）。`N` 实测 0/1/2 都出现过。
    11 份红 run 里 7 份是同一次全量里多条节点同时红（最多 5 条），4 份只有 1 条；每个 run 只有一条 pytest 汇总行（不是重跑叠加）。
  - 触发命令：CI 侧为 nightly `gate-nightly` 与 `gate1` 的 pytest-full + coverage 车道，以及 PR 侧
    `coverage-ratchet`（`src/**` 改动时触发，非必需检查；同族红已两次：41536257217 attempt1、42674181715 attempt1）；
    单文件隔离跑为 `cd <repo> && PYTHONPATH=src .venv/bin/python -m pytest tests/live_gate/test_live_gate_runner.py -q -p no:randomly`
    （隔离跑通常全绿，19 用例通过；同目录 287 用例）。
  - 树（失败树，`tests/live_gate/test_live_gate_runner.py` blob 全为 `16682dcb7b…`、
    `evaluation/live_gate/runner.py` 全为 `46811a66bd…`、`evaluation/live_gate/workspace.py` 全为 `6f2bd6c0f3…`）：
    `ae4b8de7c`（2026-10-26）、`2b04fa767`（2026-10-29..11-01）、`6734c369a`（11-03）、`b39f44ba9`（11-03..11-05）、
    `2468e5af4`（11-08）、`fb6b37f4e`（11-09）、`69e33fe1b`（11-09..11-13）、`4ec0d9f7f`（11-14）、
    `d554cbf28`（11-20）、`43ae25fb1`（11-22）。
  - 读数落盘：`~/workspace/ticket-1656/junit/pytest-<run>.xml`（11 份红 run 里 10 份有 junit；40383559809 的 junit 已被 GitHub 过期，
    改用 `junit/run-40383559809-excerpt.txt` 的 `--log` 原文）、`evidence/pytest-42565212662.xml`、
    逐条核对在 `~/workspace/ticket-1656/evidence-check.md`（在协作机 home 下，**不入库**）。
    ⚠ junit **不含** `system-out`（0 个 `<system-out` 元素），`board_projection` 的 traceback 只能从 `gh run view --log` 取。
- **根因（部分机械、部分未 pin）**
  - 机械部分（实读代码）：`evaluation/live_gate/runner.py:409` 的
    `status=Verdict.PASS if (outcome.ok and not hygiene) else Verdict.FAIL`，`hygiene` 非空 ⇔
    `workspace.teardown()` 后 `root.exists()` 仍为真（`workspace.py:102-122`）；
    `_force_remove`（`workspace.py:65-91`）逐项吞 `OSError`，最后只以 `root.exists()` 为判据，
    **没有任何「等后台写者结束」的步骤**；证据级 `deleted=all(...)`（`runner.py:593`）使任一次 attempt 的残留
    直接翻掉整份证据，validator 因此报 `sandbox_deleted` FAIL（`validator.py:296-305`）。
    替身场景 `run_failures=()` 时三次 `outcome.ok` 全 True，且失败行号落在 attempts 列表断言 / 总判定断言上
    （只有 B 的 `stub.ran`（`:328`）在失败行（`:329`）之前；A `:273` / C `:217` / D `:246` 的 `stub.ran` 在失败断言之后，执行不到），
    ⇒ 在本轮现场里，失败只来自「一次性临时根目录没删干净」。
  - 候选写者：`src/agent_harness/session/session.py:988-1007` 的 `_defer_board_projection` 用
    `loop.run_in_executor(None, …)` **fire-and-forget**（不 await、无 barrier）；
    `board_projection.py:799` 的 `path.parent.is_dir()` 与 `:812` `mkstemp` 之间是 TOCTOU，
    `:821` `os.replace` 在目录被删后抛 `FileNotFoundError`（现场：`-a3-` / `-a2-` 的 session 目录）。
  - **未 pin**：具体是哪条线程/哪一步留下残留未证实；11 份红 run 里**有 4 份完全没有 sidecar 报错**
    （41336038410 / 43646631860 / 45065210687 / 42565212662，后者四节点同红却零报错）
    ⇒ sidecar 写者既不能排除、也不能单独确认为充分原因。`_STAT_POOL`（`store.py:222-233`）只做 `os.stat`、不写盘，
    已机械排除。残留形态（tempfile 残留 vs 重建目录）亦未证实。
  - 跟踪票：**#1713**（P2 bug 票，与本条目同批落，2026-11-28 已开票）。
  - 频次（口径 C，11 份红 run）：A 6 / B 5 / C 5 / D 7 / E 6；本条目五条节点在 6 臂（#1648 的 A/B）之外另计。
  - 本条是 **pytest 节点**，不是 e2e spec；§7 抬头现述 §7.1 不在 PR 车道、§7.2 自 #1706 起已在映射表内。
    本条节点确实在 PR 侧 `coverage-ratchet`（**非必需检查**）里跑，且已两次在该车道红
    （run 41536257217 attempt1、42674181715 attempt1）。读数落盘位置也见本条目 F1，不适用抬头的 `~/1500-evidence/`。
- **F2 同树隔离重跑 ≥2 次全绿**
  - 历史上 #1648 轮在终态 HEAD、venv bin 前置 PATH 下隔离重跑 **≥10 轮全绿（每轮 287 passed）**
    （`~/workspace/ticket-1648/logs/1648-phaseB-lgloop.log` 逐轮 `N/N: 287 passed`）；
    本轮未重跑（任务书禁止跑全量/自研探针）。
  - 注意：F2 只是「能复跑成绿」，**不能**用来否定 §2 第 1 条 —— 同树也有红读数。
- **F3 零文件交集**
  - `git diff --name-status` 与本条目五条节点相关提交无交集不适用（本条不是由某张 PR 引入的）；
    可机械给出的等价证明是 blob 恒等：`tests/live_gate/test_live_gate_runner.py` 在全部失败树 + `origin/main`
    都是 `16682dcb7b…`，`evaluation/live_gate/runner.py` 都是 `46811a66bd…`，`workspace.py` 都是 `6f2bd6c0f3…`
    ⇒ 这些节点在整段观测窗口内**代码未变**，失败不是某个分支的 diff 引起的。
- **F4 基线对照**
  - 基线同签名红：**是**。C `:214` 在 `2b04fa767`（`#1643` 的 pre-fix base，2026-10-29）上就红
    （run 41336038410，2026-11-01）；更早的红在 `ae4b8de7c`（2026-10-27，run 40383559809）。
    `git merge-base --is-ancestor 5449a9e62 <该树>` 均为**非零** ⇒ `#1643` 的串行化改动当时尚未合入，
    `board_projection` 的 `FileNotFoundError` 早于它存在。
  - ⇒ `#1643` **不是引入者**（已 merged 2026-11-02），本条目**不阻塞** #1643。
- **F5 处置**
  - **§2 第 1 条命中**：同签名（C `:214`）**同树 `69e33fe1b` 上 3 次内再现 2 次**
    （42716144174 / 42894620989），同树另有 2 次 live_gate 0 失败（43302998763 / 43501307727，
    这两个 run 的 conclusion 仍是 failure，红在 `playwright e2e（Chromium）` job）。
    ⇒ 按 §2 第 1 条**不得登记为 flake**；同签名累计：C 5 次 / A 6 次 / D 7 次 / B 5 次 / E 6 次（11 份红 run）
    ⇒ 按 F5 应开票指派 owner。
  - 本轮结论：**不登记为 flake、不移出必需路径**；按「既有红 + 真 bug」承接，P2 bug 票 **#1713** 跟踪根因。
  - 用户裁决：2026-11-27 13:35 选**选项 1**（改按 flake 立案记录 + 同步开 P2 bug 票）；
    按该裁决开票（本条目由 #1656 派工落地）。
  - **该条不构成准入**：本节沿用 §7 开头的口径 —— 本节条目只把读数落盘、供协调员按 F1–F5 接手，
    **不得**读成「已登记 flake、可放上必需路径」。

---

### 7.4 `web/e2e/j-scroll.spec.ts:77`（流式中上滚真实滚轮断言单次采样 · #1741 观测 → 已修复关闭）

> 例外注（口径对齐，2026-12-25）：本条 **F4=否**——不是「基线同签名红」的既有红观测；按 #1741
> 票面指示落 §7 观测。它不适用 §7 抬头「F4 判为基线同签名红」与 `~/1500-evidence/` 口径，
> 读数落 `~/workspace/ticket-1741/logs/`；语义以本条 F1–F5 为准。
> 首版条目（2026-12-24 `c83ce34b1`）把同签名累计次数与首次观测低报（其提交标题的「既有红」
> 定性亦被证伪）；2026-12-25 按 `gh run view <id> --log-failed` 一手日志更正为下表（纠正提交
> 见 git 历史，append-only 不改旧提交）。

- **F1 名称 / 签名 / 触发命令 / 树**
  - 名称：`j-scroll.spec.ts` → `流式中上滚（真实滚轮）：浮标出现、点浮标回底并恢复跟随`（`:77`；修复前失败断言在 `:104`，修复后在 `:109` poll 的落定断言）。
  - 签名（**仅 playwright e2e 车道**）：旧 spec `:104` `expect(afterWheel).toBeLessThan(bottomTop - 5)`（`:104:22`）实得采样位移 0（Received 恒等于贴底值 bottomTop，与 Expected 恰差 5）；**非确定性**（同 run 另一视口通过）。
  - 出现频次（`gate-nightly` 失败 run，`gh run view <id> --log-failed` 逐条复核；同用例同一断言 `:104:22`）：

    | run | 日期（UTC） | head | 红视口 | Expected | Received |
    | --- | --- | --- | --- | --- | --- |
    | 37618563047 | 2026-10-07 | `dd4254814` | chromium-1920 | `< 6476` | 6481 |
    | 38938283204 | 2026-10-16 | `772d05452` | chromium-1920 | `< 6507` | 6512 |
    | 41905784803 | 2026-11-04 | `b39f44ba9` | chromium-1280 | `< 6447` | 6452 |
    | 44617115759 | 2026-11-19 | `8740ea170` | chromium-1920 | `< 6150` | 6155 |
    | 44943848341 | 2026-11-21 | `43ae25fb1` | chromium-1920 | `< 6150` | 6155 |

  - 首次观测：**2026-10-07**（run 37618563047）。**更早未扫全量**：只逐条扫了 2026-10-07 起可见的 `gate-nightly` 失败 run 失败日志（`workflowName=gate-nightly`），更早 run 未逐条核对，不声称这 5 条是全部。
  - 同 run 其他失败：37618563047 同 run 11 failed（另含 `u-project-task.spec.ts` 等两视口用例）；38938283204 同 run 1 failed（仅本条）；41905784803 同 run 2 failed（另一红 `design-tokens.spec.ts:68`，§7.1 已由 #1740 关闭）；44617115759 同 run 2 failed（另一红 `s-memories.spec.ts:309`）；44943848341 同 run 2 failed（另一红 `design-tokens.spec.ts:68`）。同期 pytest 车道（live_gate/AC6）红与本条无关。
  - 触发命令（cwd `web/`）：隔离 `node node_modules/@playwright/test/cli.js test e2e/j-scroll.spec.ts --workers=2`；全量 `node node_modules/@playwright/test/cli.js test --workers=2`。
  - 树 SHA：观测 5 树见上表（`web/e2e/j-scroll.spec.ts` blob 在 5 树 + `43ae25fb1` + `660509671e` 均为 `7a0ca2bbf6d7c62435717b9249adcf24ff4e3fda`，同一份测试代码跨 6 周同签名红）；修复前复现树 `660509671e7d5336fd27ef896fcd41684b871981`（tree `840442941297ade5ad50131deeec82845fb0966b`）；修复后冻结树 `5e1708f090751b126d8118b9bb061c9e80e9cfbc`（tree `ed41dbed03b4c5e73c830e5dcf6dd74803499837`，spec blob `5e6ed2a316655248661f8fc78a7cc6742c6b7872`）。
  - 读数落盘位置：`~/workspace/ticket-1741/logs/`——修复前 `e2e-iso-6rounds.log`、`e2e-full-2rounds.log`、`nightly-44943848341-meta.json` / `-jscroll-excerpt.log` / `-full.log`；修复后 `a-e2e-iso-6rounds.log`、`a-e2e-full-r1.log`、`a-e2e-full-r2.log`、`a-mut/`（七项变异）、`a-pytest-ac11-local.log`；脚本 `a-e2e-iso.sh`、`a-e2e-all.sh`、`a-mut-1741-v2.py`、`a-fix-jscroll.patch`。5 条 nightly run 的复核可用 `gh run view <id> --log-failed` 重跑。
  - 负载条件（有界不可复现的适用边界）：云沙箱 `shell/ia-test-1713`（共用箱，只跑测试不删；仓库 `/home/agent/1741-repo`），4 vCPU、Mem 7964 MiB、Ubuntu 26.04.1 LTS（`logs/a-sandbox-os-release.log`：`/etc/os-release` PRETTY_NAME）、Linux 6.12.120 x86_64、node v22.22.1、仓库自带 chromium-1243（未用 `/opt/meta-chromium`）；`web/playwright.config.ts` 两 project `chromium-1280`（1280×800）+ `chromium-1920`（1920×1080）、`--workers=2`、timeout 30s、expect 5s、**无 retries**；隔离跑与全量跑均为单进程 playwright（2 workers），未与其他任务并发跑同一仓库；沙箱宿主机超售情况未记录。
- **F2 同树隔离重跑 ≥2 次全绿**
  - 修复前复现树 `660509671e`（tree `840442941297…`）：隔离 j-scroll 两视口（chromium-1280 + chromium-1920，`--workers=2`）连续 **6 轮全绿**，每轮 6 passed、RC=0（19.8 / 13.1 / 13.3 / 12.5 / 12.3 / 12.0s；`logs/e2e-iso-6rounds.log`）。同树全量（两视口合计 952 个测试实例 = 476 用例 × 2 视口，`--workers=2`）**2 轮全绿**，每轮 952 passed、RC=0（22.7m / 22.4m；`logs/e2e-full-2rounds.log`）。
  - 修复后冻结树 `5e1708f09`（tree `ed41dbed…`）：隔离两视口 **6 轮全绿**，每轮 6 passed、RC=0（12.1 / 11.5 / 11.5 / 11.3 / 11.3 / 11.2s；`logs/a-e2e-iso-6rounds.log`）；全量 **2 轮**各 `952 passed`（22.5m / 22.1m；`logs/a-e2e-full-r1.log`、`logs/a-e2e-full-r2.log`）。r1 头写 `ROUNDS=2`，但被外部 kill 于 ROUND 1 结束后 ⇒ 实际只跑 1 轮（无 `RC=` 尾行、无 ROUND 2；该轮 952 passed、`✘` 0 个可核）；第 2 轮由 `ROUNDS=1` 的 r2 补跑 ⇒ r1 + r2 合计 2 轮。r2 完整 `ROUND 1 RC=0` + `ALL_DONE`。
  - 修复前 6+2 轮未复现原签名；原观测树 `43ae25fb1` 未复跑（如实披露）。
- **F3 零文件交集**
  - `git diff --name-status d554cbf28 43ae25fb1`（#1706 改动面，15 个文件）：`docs/agents/e2e_scope_map.tsv`、`docs/flake-ledger.md`、`docs/gate/550c62da2….json`、`docs/gate/6bc9126fe….json`、`docs/gate/a7f8eecc8….json`、`docs/gate/be64776bc….json`、`docs/gate/e73fc853b….json`、`docs/review_ledger.d/t1706-ac1c3-hardening.tsv`、`docs/review_ledger.d/t1706-palette-zindex-two-axis.tsv`、`docs/review_ledger.d/t1706-rereview-p1-disposition.tsv`、`docs/review_ledger.d/t1706-residual-and-layer2-control.tsv`、`tests/tooling/test_e2e_scope.py`、`web/e2e/s-memories.spec.ts`、`web/src/components/CommandPalette.tsx`、`web/src/styles/app.css`。
  - 与 `web/e2e/j-scroll.spec.ts` / `web/src/lib/followLatest.ts` / `web/src/components/Conversation.tsx` 的**交集为空**（`git diff --name-only d554cbf28 43ae25fb1 -- web/e2e/j-scroll.spec.ts web/src/lib/followLatest.ts web/src/components/Conversation.tsx` 无输出）。
  - blob 核对：`web/e2e/j-scroll.spec.ts` 在 `43ae25fb1` 与 `660509671e` 均为 `7a0ca2bbf6d7c62435717b9249adcf24ff4e3fda`，`web/src/lib/followLatest.ts` 均为 `ccecd569e6a7cc784003d8481e0ee0ef67ff68fd`。**`web/src/components/Conversation.tsx` 在两树 blob 不同**：`43ae25fb1` = `c686eb4e7be581ab32391503695967fc346fbbfd`，`660509671e` = `77d8feb67c2ca234a8ca5da5733fbb5953735e5e`（`git diff --stat 43ae25fb1 660509671e -- web/src/components/Conversation.tsx` = 20 insertions / 11 deletions）；差异块为 #1731 的 `turnsVersion` 依赖键（`useMemo` / `useCallback` / `useCurrentTurn` 依赖数组加 `turnsVersion`、`useCurrentTurn` 加参数、注释），未触及 wheel/scroll/自动贴底逻辑。6 轮隔离 + 2 轮全量是在 `660509671e` 上跑的，**未在原观测树 `43ae25fb1` 复跑**。
  - **定性口径**：与 #1706 改动面无交集；等待姿势修复后已定性（见下「2026-12-25 关闭」）。
- **F4 基线对照**
  - 修复前基线树 `660509671e`（同复现树）：**同签名红？否**（6 轮隔离 + 2 轮全量均全绿）；原观测树 `43ae25fb1` 未复跑。按 §1 F4「基线同签名红 ⇒ 走既有红 waive + 开票，不是 flake」——本条 F4=否，不走该分支（故本条不是「基线同签名红」的既有红；口径张力见开头例外注）。
- **F5 处置**
  - 首次观测日期：**2026-10-07**（run 37618563047）。
  - 累计同签名次数：**≥5**（上表 5 run；更早未扫全量）——**已达 F5 阈值（≥2）**。
  - 是否已移出必需路径：**否，已修复关闭**（`j-scroll.spec.ts` 本就不在 `docs/agents/e2e_scope_map.tsv` 的 PR 车道映射中，nightly 全量照跑；无「移出必需路径」动作可做）。
  - 指派 owner / 跟踪票：**#1741**（修复与证据见下）。
  - 与 #1740 的区别：#1740（§7.1）是基线同签名红的既有红、在同票直接修并关闭；本条修复前 F4=否（非基线同签名红），按票面落 §7 观测，2026-12-25 裁决 A 扩面修等待姿势后关闭。
- **2026-12-25 关闭（#1741）**
  - **修法**（`web/e2e/j-scroll.spec.ts`，+10 行）：真实滚轮上滚、浮标出现后，加 web-first 的 `expect.poll(top, { message: '真实滚轮上滚后 scrollTop 必须落定到 bottomTop - 5 以下' }).toBeLessThan(bottomTop - 5)` 等 `scrollTop` 落定到断言条件（同 #1740 / #1060 口径，不自研等待）；原 `const afterWheel = await top(); expect(afterWheel).toBeLessThan(bottomTop - 5)` 原样保留（`:110-111`）。位置保持段 `waitForTimeout(500)` 保留并在 `:116-118` 写明不可替代理由：负向断言（窗口内位置不得漂移）没有可等待的就绪条件，任一时刻相等都证明不了随后不回弹（同仓负向断言动作落地后短等先例）。**断言强度不降**：阈值 `bottomTop - 5` 不变、未删真实滚轮、未改 JS 合成、未加 retries、未动产品滚动逻辑、未动 `playwright.config.ts`。
  - **四项断言对照**（修复前 → 修复后，`:102` 浮标可见未动）：上滚位移 `:103-104` → `:107-109`（poll）+ `:110-111`；浮标可见 `:102` → `:102`；位置保持 `:109-110` → `:119-120`；回底恢复跟随 `:114-116` → `:124-126`。
  - **读数**：隔离两视口 6 轮全绿（每轮 6 passed）、全量 2 轮各 952 passed（r1 1 轮 + r2 1 轮，见 F2）；日志 `logs/a-e2e-iso-6rounds.log`、`logs/a-e2e-full-r1.log`、`logs/a-e2e-full-r2.log`。
  - **确定性变异红证**（7 项，沙箱仓库临时应用后即还原、未入库；脚本 `logs/a-mut-1741-v2.py`，正式日志 `logs/a-mut/` 的 v2 七份 `M1-wheel-blocked` / `M2-snapback-after-wheel` / `M3-delay-120ms-old-pose` / `M4-delay-120ms-new-pose` / `M5-pill-hidden` / `M6-pill-click-noop` / `M7-hold-drift`；同目录另有 v1 六份 `M1-wheel-listener-noop` / `M2-pill-click-noop` / `M3-wheel-intent-swallowed` / `M4-snapback-after-wheel` / `M5-delay-120ms-new-spec` / `M5b-delay-120ms-old-spec` 为被取代的历史日志、不作读数）：
    - M1-wheel-blocked（capture 阶段 `preventDefault` 阻断上滚）：红在 `:109:6` poll，`Expected < 6447 / Received 6452`（1280）与 `< 6150 / 6155`（1920），2 failed / 4 passed。
    - M2-snapback-after-wheel（每次 wheel 后下一 rAF 把 `scrollTop` 写回底）：红在 `:109:6` poll，`< 6447 / 6452`（chromium-1280），1 failed / 5 passed（1920 视口该轮通过）。
    - M3-delay-120ms-old-pose（位移延迟 120ms 落定 + 回退旧单次采样 spec，对照组）：红在旧 `:104:22` `expect(received).toBeLessThan`（`< 6447 / 6452`、`< 6150 / 6155`），2 failed / 4 passed —— 证明旧姿势会红。
    - M4-delay-120ms-new-pose（同一 120ms 延迟 + 新 poll spec）：**6 passed** —— 证明新 `expect.poll` 等到落定、不是空转。
    - M5-pill-hidden（不渲染浮标）：红在 `:102:46` `expect(locator).toBeVisible() failed`（element(s) not found），2 failed / 4 passed。
    - M6-pill-click-noop（点浮标无动作）：红在 `:125:26` `expect(received).toBeLessThan`（`< 5 / Received 800`），2 failed / 4 passed。
    - M7-hold-drift（上滚 300ms 后 500ms 观察窗内贴回底）：红在 `:120:23` `expect(received).toBe(expected)`（1280 `Expected 5652 / Received 6452`；1920 `Expected 5355 / Received 6155`），2 failed / 4 passed。
    - 失败签名可区分：各红分别落在 `:109`（poll 落定文本）、`:104`（旧单次采样，仅对照组）、`:102`、`:125`、`:120`；还原后隔离 6 轮与全量 2 轮全绿（a-e2e-iso-6rounds.log / a-e2e-full-r*.log）。
- **状态**：**2026-12-25 已修并关闭（#1741）**——同签名累计 ≥5（已达 F5 阈值 ≥2）、owner=#1741；修复后 6+2 轮全绿 + 变异红证 7 项。§7 条目不是 flake 登记、不构成准入。

### 7.5 `tests/session/test_ordered_delivery.py::test_cancelled_waiter_does_not_stall_successors` 与 `tests/web/test_send_message_attachments.py::test_ws_send_message_accepts_attachments`（#1753 观测 → 已修复关闭）

- **F1 名称 / 签名 / 触发命令 / 树**
  - 名称：`tests/session/test_ordered_delivery.py::test_cancelled_waiter_does_not_stall_successors`（`:222`）；
    `tests/web/test_send_message_attachments.py::test_ws_send_message_accepts_attachments`（`:98`）。
  - 签名：`AssertionError: 取消的等待者不该补发通知：delivered=[1]`（CI 满载变体 `delivered=[1, 2]`）；
    `AssertionError: 没有找到带附件引用的 user/message 事件`。
  - 触发命令：沙箱 `pytest -n 4 -q -p no:randomly tests`（全量并行，沙箱装 xdist）；CI `uv run pytest tests --junitxml=artifacts/pytest.xml`（coverage-ratchet/gate1 全量，**无 xdist 插件、串行**，仓库未装 pytest-xdist）；
    本机串行/单节点复核 `pytest tests/session/test_ordered_delivery.py::test_cancelled_waiter_does_not_stall_successors -q -p no:cacheprovider -p no:randomly`。
  - 树：历史观测树——issue #1753 body：tip `1c9c63e4c`（tree `851018bb6cf8`）RUN1/RUN2 与 base `660509671e`（tree `840442941297`）；issue #1753 comment：tip `dac85fe3a`（tree `545cf3e511d2`）。CI 观测树 `8fcc95994`（tree `0a88470af5b7`）。
    本票基线 `98c11dc9acdf`（tree `5b2975417514`）；修复提交 `73fb65fbe`、`8bd1863ec`、`f3791d17e`、`7f5cbca95`（tree `b125b3903c8e`）。
  - 读数（环境/树标注）：
    - 本机（3.14.10，`~/workspace/wt-1753`）自然跑未复现：基线 `98c11dc9acdf` 两节点串行 30/30（`logs/serial-30.log`）、
      ordered 单节点 natural 60/60（`logs/ordered-natural-60.log`）；fix1 后 natural 60/60 为**脏树** `HEAD d73f9cb5e / DIRTY=2`
      （未提交 fix1 工作树，`logs/ordered-natural-fix1.log`）。
    - 沙箱（3.13.16）全量：base `98c11dc9a` 1 轮 `2 failed`（AC11 + attachments 旧姿势）；
      tip `4b4846223` 2 轮各 `1 failed`（仅 AC11 既有环境红）（`logs/full-1753/`）。
    - **CI 满载自然复现（2026-12-27）**：PR #1758 coverage-ratchet run 52115993168（HEAD `8fcc95994`）
      `1 failed, 10076 passed, 79 skipped, 43 deselected`，`:247 AssertionError: 取消的等待者不该补发通知：delivered=[1, 2]`
      （同断言；变体是取消落在写完成投递之后，取消写者已按正常完成合法通知）。该轮为 CI 机器负载下**串行**全量
      （`uv run pytest tests`，plugins 无 xdist，`collected 10199 items / 43 deselected`），不是 `-n` 并行。
    - 修复后：串行 30/30（`logs/serial-30-after-fix-committed.log`、`-fix1.log`、`-fix2.log`）；focused 21 passed（`logs/focused-1753-fix2.log`）。
      CI 逐 run 指针（按 HEAD 并列，不设「终态」标签）：`8fcc95994` run 52115993168 `1 failed, 10076 passed`（复现）；
      `248cf35c5` run 52122388375 `10077 passed, 79 skipped, 43 deselected`；`d19e64c0c`（docs-only）run 52132376382 同
      `10077 passed, 79 skipped, 43 deselected`；`27bbe9171`（docs-only）run 52138973906 同 `10077 passed, 79 skipped, 43 deselected`。
    - 确定性探针（运行时 monkeypatch，不改仓库）：`logs/probe-ordered-race.log`（0.1s 调度延迟）、
      `logs/probe-attachments-race.log`（0.2s 落盘延迟）。
- **根因（机械）**：两节点均为**测试等待姿势缺陷**，非产品竞态。
  - ordered：`_record_store_writes` 在 `append_event` 外层、拿 store 写锁前记录 `entered`，与「已拿更小 seq」无因果；
    取消写者拿 seq=1 后 follower 可能先拿锁，测试把 follower 的 seq 误当取消写者被通知 → 移至锁内 `_last_seq_on_disk`
    取号前记录（`store.py:613-645`）。其二（CI 满载暴露）：旧姿势只靠组提交夹具 60ms 错峰时间窗保证 cancel 先于写完成；
    窗口被越过时取消落在投递之后 → `7f5cbca95` 在 `_GroupFlush.commit` 按住取消写者直到 `CancelledError` 返回
    （同文件 `hold_first_commit` 先例），取消发生在写未完成窗口成为顺序事实。
  - attachments：`launched` 回执只表示 detached run 已启动，`user/message` 由 runtime `append_async` 稍后落盘；
    测试在 WS 上下文退出后立刻读盘（退出停 loop 使未落盘 run 被取消）→ 改为上下文内有界等待 durable 落盘（10s deadline）。
- **F2 同树隔离重跑**：≥2 次全绿（串行 30/30、natural 60/60）。CI 满载红的本地确定性红/绿证（运行时插件
  `logs/sim_slow_follower_plugin.py`，follower 的 `append_event` 睡 0.2s；脚本 `logs/ci-red-repro-5rounds.sh`）：
  旧姿势（`8fcc95994` 版测试，blob sha256 `0733f41f3660…`）**5/5 红**（`logs/ci-red-repro-old-pose.log`，每轮完整输出含
  `:247 AssertionError: 取消的等待者不该补发通知：delivered=[1, 2]` 与 `ITER n RC=1`），
  按住版（`7f5cbca95` 版，blob sha256 `77d435e43937…`）**5/5 绿**（`logs/ci-red-repro-new-pose.log`，每轮 `1 passed` 与 `ITER n RC=0`）；
  两份日志均含 HEAD `d19e64c0c` / tree `ebd50db1802b`（docs-only；测试文件与 `248cf35c5` 恒等）/ Python 3.14.10 / 插件路径 / 逐轮完整输出 + `SUMMARY`。
- **F3 文件交集**：本票是**测试修复票**（改的是失败节点所在的两个测试文件本体的等待姿势），故「与失败 spec
  零文件交集」不适用；事实面：`src/`、`web/` 零改动（`git diff --numstat 98c11dc9a..HEAD` 无 src/web 文件），
  其余改动仅为两测试文件、`docs/flake-ledger.md`、审查台账行、gate 收据。
- **F4 基线对照**：基线 `98c11dc9acdf` 沙箱全量 1 轮 `2 failed`（AC11 既有红 + attachments 旧姿势红）；
  修复树 `4b4846223` 2 轮各 `1 failed`（仅 AC11 既有环境红）；CI fix2 `248cf35c5` run 52122388375、
  `d19e64c0c` run 52132376382、`27bbe9171` run 52138973906 全量均 `10077 passed, 79 skipped, 43 deselected`。
- **F5 处置（已由 #1753 关闭）**：同签名累计——#1741 历史全量 ≥2（issue #1753 body tip `1c9c63e4c` RUN1/RUN2；
  comment tip `dac85fe3a` 1 次）+ 本票 CI 满载自然复现 1 次（run 52115993168）；按 §2 第 1 条该形状**必须按真 bug 立案**，
  已由 #1753 立案并在本票修复关闭（非放行 flake）：按 §1 F1–F5 与 §2 第 1 条，**不新增 §8 准入条目**。
  读数与探针落盘 `~/workspace/ticket-1753/logs/`（`probe-ordered-race.log`、`probe-attachments-race.log`、
  `mutation_proof.log`、`mutation_proof-fix2.log`、`serial-30-after-fix-committed*.log`、`ci-red-repro-{old,new}-pose.log`、
  `focused-1753-fix2.log`、`full-1753/`）。
- **统计时点**：本条记录截至写时 HEAD `27bbe9171`（docs-only）；后续 docs-only 提交不改变测试面（两测试文件 blob 恒等），
  最新 HEAD 的 CI 以 `gh pr checks 1758` 为准。
- **状态**：**2026-12-27 已修并关闭（#1753）**——修复提交 `73fb65fbe`、`8bd1863ec`、`f3791d17e`、`7f5cbca95`；
  确定性变异红证 6 项（`logs/mutation_proof.log` / `logs/mutation_proof-fix2.log`，逐项行 + SUMMARY）；
  §7 条目不是 flake 登记、不构成准入。

---

## 8. 已准入 flake 登记

> 本节条目按 §1 的 F1–F5 逐项填写、读数落盘；与 §7「既有红观测」的区别是：§7 **不构成准入**，
> 本节**构成准入**。准入 ≠ 永久豁免：F5 的累计计数与「移出必需路径」在条目内如实维护。

### 8.1 `tests/session/test_multiturn_delivery.py::test_deliver_skips_cancelled_and_delivers_one`（#1495）

- **F1 具名 / 签名 / 触发命令 / 树 SHA**
  - 名称：`tests/session/test_multiturn_delivery.py::test_deliver_skips_cancelled_and_delivers_one`
  - 失败签名：`agent_harness.session.errors.ActiveRunConflict: session has an active run`，
    抛出点是 `src/agent_harness/session/service.py` 的 `resume_and_launch` 锁内复查
    （`self._run_manager.get_active(session_id) is not None`），调用链为
    `deliver_next_undelivered` → `resume_and_launch`。含义：用例已等到「预热 run 的 `get_active`
    为 `None` 且 `run/completed` 已落盘」，但满载（2 vCPU 上 `-n 4`）下 `_drive` 的 finally
    收尾还没跑完，`deliver` 撞上仍在途的 run。**非确定性**：全量里只此一例，隔离跑全绿（见 F2）。
  - 触发命令（仓根）：
    1. 全量：`PYTHONPATH=<tree>/src .venv/bin/python -m pytest tests -q -n 4 -p no:randomly --basetemp=<home 下目录>`
       （2 vCPU，且机器上另有并发负载时）
    2. 隔离：`PYTHONPATH=<tree>/src .venv/bin/python -m pytest tests/session/test_multiturn_delivery.py::test_deliver_skips_cancelled_and_delivers_one -q -p no:randomly`
  - 树 SHA：全量读数跑在修复前工作树上（`progress.md` 记录改动面为 79 改 + 1 新文件），该工作树内容
    随后原样提交为 `bee2da5a4`（`git rev-parse bee2da5a4^{tree}` = `fb20bf1767820ff1ea0682a03d985dcbfbf8c99a`；
    相对 `9f00ec9ad` 恰为 79 M + 1 A，与记录一致）。本批在 `bee2da5a4` 的干净 worktree 上复跑（见 F2）。
  - 读数落盘：
    - 失败现场：`/home/hatch/full1495f.log`（`:1822` 起 traceback、`:3015` FAILED 行；
      汇总 `:3036` = `30 failed, 9637 passed, 183 skipped, 1 warning, 17 errors in 2098.19s`）
    - 基线定向读数：`/home/hatch/base1495-same-ids.log`（46 条红项定向重跑，`29 failed, 1 passed, 17 errors`；
      该节点在基线树上通过）
    - 本批复跑日志：`~/workspace/ticket-1495/evidence/flake-multiturn-*.log`（见 F2 逐份列名）
- **F2 同树隔离重跑 ≥2 次全绿**（读数均在 `~/workspace/ticket-1495/evidence/`）
  - 失败树 `bee2da5a4`（本批新建干净 worktree、无未提交改动）单测隔离 3 次全绿：
    `flake-multiturn-failtree-1.log`（1 passed / 11.77s）、`-2.log`（1 passed / 5.96s）、
    `-3.log`（1 passed / 6.61s）。
  - 修复树（`d30e2b94e` + 修复笔工作树）单测隔离 3 次全绿：
    `flake-multiturn-serial-{1,2,3}.log`（1 passed；1.00s / 0.91s / 0.78s）。
  - 修复树整文件 4 次全绿：`flake-multiturn-file-{1,2,3,4}.log`（27 passed ×4；12.76–13.51s）。
- **F3 零文件交集（机械证明）**
  - `git diff --name-status 9f00ec9ad bee2da5a4 -- tests/session src/agent_harness/session`：**输出为空**
    （本票分支相对基线未改会话域任何文件）。
  - blob 恒等：`tests/session/test_multiturn_delivery.py` 在 `9f00ec9ad`、`bee2da5a4` 与本批 HEAD 上
    均为 `2986fc57424013c21538bd0a15ea046e732c7a8e`。
- **F4 基线对照**
  - 基线树 `9f00ec9ad`：**没有同签名红的观测**——唯一基线读数是上述 46 条定向重跑，该节点通过。
    因此本条目不是「既有红 waive」（§2 第 1 条不适用），判为负载敏感 flake。
  - 旁证（同文件、**不同签名**，不登记）：本批在基线 worktree `base1495-wt` 上单跑整文件时，
    `test_burst_queue_on_idle_session_keeps_every_input` 在 15s 等待上超时
    （`evidence/flake-multiturn-base-file.log`，`1 failed, 26 passed`）——同文件另一条等待型断言
    在负载下也会红，与「该文件对机器负载敏感」一致。该条只观测到 1 次、无签名重复，仅记读数备查。
- **F5 登记与 owner**
  - 首次观测：2026-10-29（`full1495f.log`，本票全量）。
  - 累计同签名次数：**1**（本票全量 1 次；基线与修复树上的多次定向 / 整文件跑均未再现）。
  - 是否移出必需路径：**否**（F5 要求累计 ≥2 次未修才移出；当前 1 次，保留在必需路径，nightly 照跑）。
  - 独立确认栏：Spec 轴复审（`review-1495-spec.md` 第 52 / 90 行）独立复跑该节点 3/3 绿、
    `tests/session` 单跑 1188 passed / 4 skipped，结论一致；其原始日志未随报告存档（Spec P3-2 已记为
    载体缺口），故本条目**不以该读数作为 F2 证据**，F2 只用本批落盘的日志。
  - 指派 owner / 跟踪票：暂无（首次登记，未达开票阈值）；同一签名累计到 2 次时按 F5 开票并指派。
- **状态**：**已准入**（F1–F5 齐备；不移出必需路径）。
