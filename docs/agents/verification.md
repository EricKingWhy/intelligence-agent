# 验证车道表（改了什么 → 跑哪条 → 期望证据）

> **这份文件的用途**：把"这次该跑什么"从**记忆**变成**查表**。
> 起因：SDD 的完整门禁一次是分钟到十几分钟级，而"改一个简单小功能也要等一小时"里，
> 大量时间花在与本次改动无关的检查上；同时反向的事故也在发生——**该跑的没跑**
> （例如 `scripts/check_review_coverage.sh` 长期依赖 coreutils、在本机从未真的执行过）。
>
> 权威来源：`AGENTS.md` §14.10（集成前门禁清单）、`docs/SDD_WORKFLOW_PROTOCOL.md` §7
> （逐票验证与集成门禁）。本文只做**映射**，不新增门禁。

---

## 0. 一句话

```bash
# 推送前（≤60s，机械项）
python scripts/gate0.py          # 或让 .githooks/pre-push 自动跑

# 集成前（完整门禁，分钟级；一个冻结树只跑一次）
```
完整门禁 = §2 的**全部机械车道 ①–⑪**（`AGENTS.md` §14.10 清单 + 协议 §7 第 6 条点名的工具）；
其中**长耗时**的那几条（②③⑤⑩⑪）命令见对应小节（④ `tsc -b` / ⑦ 生成物守卫是秒级、且已在 Gate-0 里；⑤⑩ 本文件未在本批实测耗时）。**Gate-0 ≠ 完整门禁**（见 §4）。

**服务端同一套闸门（2026-09-26 起）**：`.github/workflows/gate0.yml` 在 PR 上跑**同一份**
`scripts/gate0.py`，是 `main` 的**必需状态检查** `gate0`。它挡的是「忘了跑」与「本地
`--no-verify`」；**本地绿推不出 CI 绿**（平台差异，见 §4），它是**门禁而非可选**。

---

## 1. 决策表

| 改了什么 | 至少跑 | 谁跑 |
| --- | --- | --- |
| 任何文件 | ⑨ `git diff --check` + ⑧ 覆盖闸门 | Gate-0（自动） |
| `src/**` 的 `.py` | ① ruff + ② 后端全量 pytest | Gate-0 跑①；②在冻结树 |
| `session/event.py` 或任一生成物 | ⑦ 的生成物同步守卫（**必跑**；跨 `src`↔`web` 的只有这一条） | Gate-0（自动） |
| `web/**` | ④ tsc + ⑥ oxlint + ⑥b stylelint + ⑤ vitest | Gate-0 跑④⑥⑥b；⑤按需 |
| `web/**` 的交互 / 渲染 | ⑪ playwright e2e（+ 必要时 ⑫ 真机验收） | 人工 |
| 任何"要进 main"的批次 | ①–⑪ + 两轴独立审查 | 人工，冻结树 |
| `evaluation/live_gate/**` 或票面要求"真模型 + 生产工具"的证据 | ⑮ Live Gate（**需真凭证**；`validate` 复核入库证据） | 人工，冻结树（不进推送前 60s 快车道） |
| `src/**` 的变更行（PR 面） | ⑯ 变更行覆盖率棘轮（60%；基线留痕随 gate1 / nightly） | CI（`coverage-ratchet` 工作流，**非必需检查**） |
| 只想重跑失败的那一条 | `python scripts/gate0.py --only <lane>` | 人工 |
| 一次改动只重跑受影响的那些 | `python scripts/gate0.py --affected <rev>`（见 §2 ⑭；<rev> 亦可为 `A..B`；**只内联 pytest 子集**） | 人工 |

---

## 2. 车道清单

实测耗时 = 2026-09-22 在本仓（tip `22aa291`、win32、`.venv` 就绪）当次读数；
**热缓存**指 `.ruff_cache` / `tsconfig.tsbuildinfo` 已存在。未实测的一律标注，不填数字。

### ① 后端静态检查 — `ruff check .`

- 命令：`.venv/Scripts/ruff.exe check .`（仓库根）
- 期望证据：`All checks passed!`，退出 0。
- 实测：冷 3.3s / 热 0.5s。
- 注意：**仓库没有任何 ruff 配置文件**（`ruff.toml` / `.ruff.toml` / `[tool.ruff]` 全无）；
  生效的是 ruff **上游默认规则集**，而 0.16.3 的默认集已经很宽（实测 `--isolated` 下
  一个 4 行探针即触发 `UP009`；`S110` / `BLE001` / `PLW1510` / `FURB188` / `PIE810` 也在默认集内）。
  ⇒ "牙齿"够用，但**强度随 ruff 版本漂移**（`ruff>=0.16.3` 无上界）；升级 ruff 时若本车道突然变红，
  那是规则集变了，不是代码变差了。

### ② 后端全量测试（冻结树，只跑一次）

- 命令（用户 2026-09-21 指令，协议 §7 第 6 条）：
  `PYTHONUTF8=1 .venv/Scripts/python.exe -m pytest -q -p no:randomly`
- 期望证据：`N passed / M skipped / 0 failed / 0 errors` **连同**跑它的 sha 与 `git rev-parse <sha>^{tree}`。
- 耗时：分钟级（历史读数见 `docs/phase_status/2026-09.md`，本批未重跑）。
- **环境前置**：`.venv` 须是 `uv sync --locked --all-extras` 口径。缺 `memory` extra 时，
  本命令在**收集期**即 `ModuleNotFoundError: No module named 'langgraph'`
  （`tests/memory/test_langmem_store_actions.py:24`，rc=2）——不是用例失败。
- **收集面**：本命令是**无参数**的仓库根调用，靠 `pyproject.toml` 的 `testpaths = ["tests"]` 收口；
  去掉它，收集面就是整个 rootdir，会走进根下两棵 **gitignored** 的打包产物树
  （`desktop/dist-installer/`、`desktop/installer/staging/`，各含一份 Python 运行时）
  ⇒ **一个用例都不跑**的访问违例（`rc=3221225477`，Git Bash 下 `rc=139`），输出里没有任何
  失败签名；CI 的检出里没有那两棵树 ⇒ 只有建过安装包的机器会踩到。
  判据：`tests/tooling/test_pytest_root_scope.py`（#856）。

**历史 Gate 收据对象前置（#1517）**：完整克隆仍可能缺少未被分支或标签引用的历史提交。运行 `python scripts/fetch_gate_receipts.py` 从 `origin` 获取缺失对象并保留到 `refs/gate-evidence/`；失败时按错误中的 SHA 检查远端和访问权限，不能跳过收据校验。运行 `pytest tests/test_1353_ac11_gate_evidence.py` 仍须核对每张收据的真实 tree 和唯一批准的历史例外。离线交接用下面的显式 ref bundle 脚本（不再用 `git bundle create --all`：维护者 clone 里可达档案例外对象 1696353d 的 stale 本地引用会被 `--all` 带进接收端）。远端已无法提供的对象仍需从有该对象的可信仓库获取，不能视为有效证据。

**离线证据 bundle（#1759）**：制作端在干净分支上跑 `python scripts/gate_evidence_bundle.py create <绝对路径/evidence.bundle>`（脚本内部先跑 `fetch_gate_receipts.py`：把 9 个悬空收据对象锚到 `refs/gate-evidence/`；对象已在本地时脚本会直接建锚）。脚本只打**显式 ref 清单**（`HEAD`、当前分支（若其可达档案例外则拒绝）、`refs/remotes/origin/main`、全部 `refs/gate-evidence/*`；其他本地分支不打包），不用 `--all`（维护者 clone 的旧分支如 `claude/1499-coverage-baseline-ratchet`、`refs/tmp/1702probe` 可达档案例外对象 1696353d，打进去会让接收端触发「marked unverifiable although its source object is available」）。`create` 拒绝 HEAD 可达该档案例外对象、跳过可达它的分支，并打印 `git bundle list-heads` 留证。接收端用 `python scripts/gate_evidence_bundle.py receive <bundle 绝对路径> <新目录>`（或已有 bundle clone 里只传 bundle 路径）：脚本在仓内跑 `git bundle verify`、从 bundle 路径导入 `refs/gate-evidence/*`（离线，无需 origin 网络）、断言每个非档案例外收据对象在场且档案例外对象不在对象库；bundle 里带进 1696353d 或缺悬空对象即非零退出并报出对象。老姿势（`git bundle create --all`，或只带 `HEAD` 的 bundle clone 后不 fetch 证据 ref）会触发 `pytest tests/test_1353_ac11_gate_evidence.py` 的两个失败分支，新姿势不会再触发。

### ③ 后端全量（本机沙箱绕行）

- 命令：`./scripts/run_tests_clean.sh [target]`
- 为什么：本机 WorkBuddy 沙箱经 `PYTHONPATH` 注入 `sitecustomize.py`，拦截 `Path.unlink()`
  并维护**跨测试累积**的删除配额；全量 pytest 后期配额耗尽 ⇒ 若干 `tests/evaluation/*`
  "随机"失败（`[safe-delete][SAFE_DELETE_BULK_CONFIRM_REQUIRED]`）。该脚本把 `PYTHONPATH` 清空。
- 期望证据：同 ②。

### ④ 前端类型检查 — `tsc -b`

- 命令（`web/`）：`node node_modules/typescript/bin/tsc -b`
- 期望证据：**无输出**、退出 0（`tsc` 只在出错时说话）。
- 实测：冷 22.7s / 热 10.8–14.7s。**不写进工作树**（`tsbuildinfo` 不产生未跟踪文件，已实测）。
- 注意：这是**类型检查**，不含打包。⑩ `vite build` 是另一条。

### ⑤ 前端单测 — `vitest run`

- 命令（`web/`）：`node node_modules/vitest/vitest.mjs run`
- 期望证据：`Test Files … / Tests N passed`。
- 耗时：未在本批实测（按 spec 数规模判断为十秒级，不要在这里写死数字）。
- 性能专用配置：`node node_modules/vitest/vitest.mjs run -c vitest.perf.config.ts`。
- 性能车道的测量协议与 CI 判定口径（#1733）：协议见 `docs/STREAMING_UI_10K_BENCHMARK.md`「测量协议」节；nightly `perf` job 设 `PERF_CI_MODE=1`，**只判比例探测器/正确性断言，绝对计时预算只记录不判定**（本地 `pnpm test:perf` 不设该 env，照常硬判）。

### ⑥ 前端 lint — `oxlint`

- 命令（`web/`）：`node node_modules/oxlint/bin/oxlint`
- 期望证据：退出 0；配置在 `web/.oxlintrc.json`（`react` / `typescript` / `oxc` 插件）。
- 实测：冷 4.4s / 热 0.6s。

### ⑥b 前端样式 lint — `stylelint`（#1364）

- 命令（`web/`）：`node node_modules/stylelint/bin/stylelint.mjs --config stylelint.config.mjs
  "src/**/*.css"`
- 规则（**唯一真值**在 `web/stylelint.config.mjs`）：`color-no-hex` + 声明值禁
  `rgb()/rgba()/hsl()/hsla()` —— 颜色只能来自 `web/src/index.css` 的 token。
- 放行面（三处，均须在同文件留注释说明）：token 定义块用成对
  `stylelint-disable color-no-hex, declaration-property-value-disallowed-list`；mask 停止位与
  `var(--x, #hex)` 兜底用 `stylelint-disable-next-line color-no-hex`；新增颜色先落 token。
- 期望证据：退出 0、无输出。**验证规则本身有效**：往任一 CSS 塞 `#123456` 必须退出 2（否则
  规则可能被写成 no-op，全仓仍绿）。

### ⑦ 机械守卫（生成物同步 + 验证映射 + 索引可执行位 + 收据锚点 + e2e 选测 + CI 3.14 验证）

- 命令：`PYTHONUTF8=1 PYTHONPATH= .venv/Scripts/python.exe -m pytest
  tests/test_event_types_generated.py tests/test_event_vocabulary_generated.py
  tests/test_verification_map.py tests/test_exec_bit_matches_shebang.py
  tests/tooling/test_gate0_bootstrap_anchor.py tests/tooling/test_e2e_scope.py
  tests/tooling/test_ci_python314_validation.py
  -q -p no:randomly -p no:cacheprovider`
- 守卫对象（六类；**清单的唯一真值是 `scripts/gate0.py::GUARD_TESTS`**；「（N 文件）」这个计数
  在车道描述与本文两侧都有，由 `tests/test_exec_bit_matches_shebang.py` 一处断言对账 ⇒ 改一处
  忘另一处会红）：
  1. **生成物同步**：`src/agent_harness/session/event.py`（词汇**唯一真值**）→ 生成物
     `web/src/generated/event-types.ts`（`scripts/gen_event_types.py`）、
     `tui/src/generated/event-types.ts`（同脚本；#1498 起 TUI 词汇也从这里取，产物落在
     tui 包内以满足 `rootDir: "."`）与 `docs/EVENT_VOCABULARY.md`
     （`scripts/gen_event_vocabulary.py`）。
  2. **验证映射**：见 §2 ⑭。
  3. **索引可执行位 ⇔ shebang**（P0-2）—— **本条是这七文件里机制叙述的权威处**，判据
     `scripts/check_exec_bit.py`（判据脚本与用例只写操作约束 + 指回本处）：
     - **它补的是 `ruff` 的 `EXE001`**（`Shebang is present but file is not executable`）：那条
       规则只在 Unix 生效，而本仓 `core.filemode=false` ⇒ 本地 `ruff check .` **看不见**
       「带 shebang 但索引模式不是 `100755`」。两次「本地绿 → CI 红」的事故都出自它：
       `99a744fe`（在 `main` 上补 7 个脚本的可执行位）、`2d3761c`（`scripts/live_gate.py` 索引
       `100644` → `100755`）。
     - 判据 = 被跟踪的 `*.py` / `*.pyi` 里，凡 **blob 以 `#!` 开头**（位置口径：字节 0）者，
       索引模式必须是 `100755`。读**索引模式**（`git ls-files -s`）+ **blob 头部**
       （`git cat-file --batch`）⇒ 不受工作树权限 / `core.autocrlf` / 本地未提交编辑影响。
     - **范围只到 `*.py` / `*.pyi`**（`ruff` 的 lint 面）。`.sh` / `.ps1` / `.mjs` 带 shebang 而
       `100644` 是本仓**现状且无害**（一律经解释器调用），纳入会立刻产生 **11 条误报**
       （2026-09-27 实测：`.specify/scripts/powershell/*.ps1` ×6、`dev.sh`、
       `docs/integration/verify-before-merge.sh`、`scripts/check_review_coverage.sh`、
       `scripts/run_tests_clean.sh`、`web/scripts/preflight-port.mjs`）；反方向（`100755` 而无
       shebang）本仓 0 例、上游口径未核对 ⇒ 同样不纳入。
     - **BOM 开头的 `#!`（`EF BB BF` + `#!`）刻意不报**：判据是位置口径。该形状**不是**盲区
       —— 本地 `ruff` 的 `EXE005`（`shebang-not-first-line`；默认规则集启用、**无平台门控**）
       在有 BOM 时就已必红，而 `chmod +x` **修不掉** EXE005 ⇒ 并进来只会给出误导性修法。
       2026-09-27 实测（ruff 0.16.3 = `uv.lock` 钉的版本）：`#!` 在字节 0 ⇒ 本地全绿（＝本守卫
       要补的那条缝）；BOM + `#!` / 空行 + `#!` / 第 2 行的 `#!` ⇒ 本地一律 `EXE005` 红。
       ⇒ **「本守卫 ∪ 本地 ruff」覆盖 `EXE001` 的文件集**：`#!` 不在字节 0 时，`EXE004`/`EXE005`
       必有其一起（二者是互补的），而在字节 0 时本守卫自己看得见。
     - **fail-closed 两处**：blob 读不到 ⇒ 判**违例**（不是跳过，与 `check_review_coverage.py`
       同口径）；索引含**未合并条目**（stage ≠ 0）⇒ 直接报错退出，不按 stage 0 的语义读。
     - 修法：`git update-index --chmod=+x <path>` —— 改**索引**，不是关掉 CI 那条 ruff 规则。
     - **已知边界（登记，不修）**：本守卫的输入面是**整份索引**，而 `--affected` 按改动面选车道 ⇒
       给 `scripts/` 之外的 py 文件新加 shebang 时，`--affected` **不会**跑本守卫。2026-09-27 实测：
       全仓 **9 个带 shebang 的 py 全在 `scripts/`**，而 `scripts/` 行含 `guards`
       ⇒ **现实面全覆盖**，缺口只在理论面。**不承重**：`--affected` 依设计只做**失败后的增量
       重跑**，推送前与集成前两处真门禁恒跑全量 7 条（§4「`--affected <rev>` 的边界」）。
       **解除条件**：要把 `guards` 升进「每行必列」集合（现为 `diff-check` + `coverage`，见
       `verification.map.tsv` 表头）需一并改整张映射表 + `tests/test_verification_map.py`
       的必列断言 + 本节 —— 那是「哪些车道无条件恒跑」的**规格级**选择，**未获批不做**。
  4. **收据锚点**（#1662）：`_RECEIPT_BOOTSTRAP_SHA` 必须解析得出、是 HEAD 的祖先，且**每一棵
     带着这个常量的树都拿得到该锚点**（常量与锚点一起传播）。理由：`receipt_present_check` 把
     `merge-base --is-ancestor <bootstrap> <c>` 失败一律读作「早于锚点 ⇒ 范围外」，锚点若不在某
     棵树的历史里，那棵树范围内**全部**提交都被机械豁免——判据看着还在、实际被挖空。第 3 条断言
     同时是「锚须落在**共享**历史里」的一般形式：锚点随合并进 `origin/main` 后，origin/main 与
     从它切出的分支都带该常量 ⇒ 自动被要求「锚点是它们的祖先」；合并前锚点按 #1662 裁决 A 是
     分支私有的，故不另写只认 origin/main 的断言（那在合并前必然红）。
     变异（按断言身份记，不引行号）：常量改成可解析但非祖先的 sha（`2b04fa767…`）⇒ 第 2 条**且**
     第 3 条红（未提交时第 2 条红 + 「没有任何树含锚点」前置红）；拼成仓里不存在的 sha（`…dda8a`）
     ⇒ 第 1 条**且**第 3 条红（未提交时连带同一前置红；第 2 条在该用例里不会被求值）；唯一单条红
     是「另造一个带常量、无锚点的**非 HEAD** ref」⇒ 第 3 条单独红（offenders 指名该 ref，第 2 条
     仍绿）。实测明细见 `tests/tooling/test_gate0_bootstrap_anchor.py` 模块 docstring。
  5. **PR e2e 选测**（#1500）：`scripts/e2e_scope.py` 的选测口径与 `e2e-smoke.yml` 的接线。守
     「常驻 14 支不因相关性算法消失（`ALWAYS` 行）」「`web/src/**` 的未映射**非测试**文件
     fail-closed（退出 2、不打印 `SPECS:`）；其余未映射 `web/**` 只 warning + 常驻 14」「表里
     点名的 spec 都在盘上」「workflow 不写死 spec 且保留 `paths-ignore: ['docs/**']`」。
  6. **CI 3.14 验证**（#1745）：`gate0.yml` 的 job 仍只有 `gate0`、`name: gate0`、无
     `strategy.matrix`（分支保护必需检查名不被矩阵后缀打散）；`gate1.yml` 有独立
     `backend-py314`（Python 3.14、`uv sync --locked --all-extras --python 3.14`、
     `uv run --python 3.14 pytest tests`），且既有 `backend` 仍钉 3.13 + 原覆盖率命令。
- **同一车道另含 `receipt-present` 收据在场子检查**（issue #1338 改动 3）：guards 全绿后，对本 PR
  `merge-base(origin/main,HEAD)..HEAD` 的每笔非纯 docs / 非纯收据落盘提交，要求 HEAD 树里有可用 `docs/gate/<被测树 sha>.json`（§8.1 传递亦可）；首周 warn-only。
  读失败日志**别只 grep `missing receipt`**：warn-only（首周宽限）期该子检查的违规行带
  行内前缀 **`warn-only missing receipt for …`**（#1598），单行自证不计数；无前缀的
  `missing receipt for` 即硬口径阻断项，另有文末 `失败车道：coverage`/`guards` 汇总与
  `❌ 未审查且未声明` 行可交叉确认（2026-10-25 #1578 诊断实录）。
  被测树 `t` 接受的形状见 `scripts/gate0.py::receipt_present_check` 的 docstring（**④ = 分支冻结
  tip 覆盖**，#1553 用户 2026-10-23 亲裁 A 案）：多笔代码提交的分支**不必逐笔各跑一次全量**——
  tip 树跑过一次全量、其后至 HEAD 每笔都是纯 docs / 纯收据落盘，则中间各笔按 ④ 视为被那棵被测树
  覆盖（后果：**不必**为每笔中间提交各跑一次全量）。
  ⚠ ④ 不保证「c 的改动仍在 t 的树里」：它只验 `c` 是 `t` 的祖先 + tail 安静。c 的改动若在
  tail 之前被回滚掉，净效果不在被测树内 —— ④ 认的是**提交图关系**，不是**内容包含**。
  ⚠ fail-closed 边界：`t..HEAD` **逐笔**判，任一笔含代码（哪怕是"加了又删"）⇒ ④ 对该 `t` 不成立；
  空提交同样不成立（该 `t` 的 ④ 整体失效，不是"多跑一次全量"）。
- 期望证据：`7 passed`（生成物 2 文件）+ `22 passed`（验证映射守卫，见 §2 ⑭）+
  `12 passed`（索引可执行位守卫）+ `2 passed`（收据锚点守卫，2026-11-01 #1662 实测）+
  `17 passed`（e2e 选测守卫，#1500；2026-12-26 #1745 实测 17 例，旧文 15 为 #1731 后未同步的存量漂移）+
  `2 passed`（CI 3.14 验证守卫，#1745） = **`62 passed`（7 文件）**（2026-12-26 #1745 实测 62 passed）。
- 实测（2026-09-27，本机）：4 文件 38 例；索引可执行位守卫自带的**两次真子进程**跑 CLI 是
  该文件的主要成本（`--durations` 实测：`test_cli_refuses_an_unmerged_index` 要真造一次
  三方冲突 ⇒ **9.98s**，是本车道最大单项；次之 `test_cli_flags_the_incident_shape_in_a_real_repo`
  5.03s；该文件 4 文件合计 23.97s）。三个口径都记下，**引用某个数时请连同它的来源一起给**：
  `--only guards` 同树两点 **17.8s / 25.0s**；冻结树裸全量落盘的
  `docs/gate/781a3477ecad49561e961eb1df88967e08973cbe.json` 记 **`guards` = 12.97s**
  （同笔 `wall` 35.44s、`tsc` 16.86s）。差异来自机器负载与冷/热缓存，**不是判定**。
  同机全量扫描（63 份 `docs/gate/*.json`）：`guards` 中位 **4.20s**、`tsc` 中位 **11.68s**；
  高负载下本批实测到 `guards` **53.34s** / `tsc` **84.16s**（同代码 `--only tsc` 三次
  **30.66 / 42.99 / 84.16s**）⇒ 引用耗时务必连带来源与负载。
- 漂移时先跑生成器：`uv run python scripts/gen_event_types.py` / `... gen_event_vocabulary.py`。

### ⑧ 审查覆盖闸门

- 命令：`.venv/Scripts/python.exe scripts/check_review_coverage.py`
  （`--list` 只打印三元组、有缺口退 2；`LEDGER=<path>` 可换台账）
- 期望证据：`提交总数 X / 已审查 Y / 待判定 Z`，且每条待判定 commit 都有归属
  （审查行 / `[whitelist]` 的 docs-only / 恰好只改台账），最后打印
  `✅ 台账覆盖闸门通过：<base>..HEAD …`，退出 0。
- 实测：**3.6–7.1s**。
- ⚠ 台账从**工作树**读（不读 HEAD 版）⇒ 必须在**干净检出**上跑。
- ⚠ 它是**声明式**闸门：只证明"每条 commit 都有归属"，**不证明审查真实发生过**——那由人对账
  （协议 §7 第 8 条的信任边界）。
- 参考实现：`scripts/check_review_coverage.sh`（**语义参考、冻结**——协议按行号引用它的
  `DOC_PATTERN` 与 fail-closed 形状；但它依赖 coreutils，在缺 coreutils 的 sh 下跑不动）。

### ⑨ 空白 / 冲突标记

- 命令：`git diff --check`（工作树）；查提交范围用 `git diff --check <base>..HEAD`。
- 期望证据：无输出、退出 0。实测：<1s。

### ⑩ 前端构建 — `vite build`

- 命令（`web/`）：`node node_modules/vite/bin/vite.js build`
- 期望证据：构建成功、产物在 `web/dist`。耗时：未在本批实测（秒到十秒级）。

### ⑪ 前端 e2e — playwright

- 命令（`web/`）：`node node_modules/@playwright/test/cli.js test --workers=2`
- ⚠ 端口纪律：`web/playwright.config.ts` 写死 `:5173` 且 `reuseExistingServer: false` +
  `vite --strictPort` + `scripts/preflight-port.mjs` 预检。**若验收用的 dev server 占着 5173，
  本车道会拒绝启动**（这是有意的：#209 实测复用了别人的 server ⇒ 18 failed 假红）。
- ⚠ 真机验收车道的前提（`:8000` 上是哪个 clone、`/api/capabilities` 期望）见
  `docs/ACCEPTANCE_LANE_ENV.md`；对着错的后端跑会得到**假阴性**。

### ⑫ 真机验收（浏览器证据）

- 需要"看得见的证据"（控件可达性、渲染条件）时走 `docs/ACCEPTANCE_LANE_ENV.md` 的车道。
- 判据不是"页面能打开"，而是该文件 §2 的 `/api/capabilities` 期望与
  `docs/ACCEPTANCE_CONTROL_INVENTORY.md` 的控件清单对账。

### ⑬ Gate-0（聚合入口，**不新增门禁**）

- 命令：`.venv/Scripts/python.exe scripts/gate0.py`
  （`--since <rev>` 额外查该范围的空白/冲突标记并报告改动面；`--only <lane>` 单条重跑；`--list` 列车道）
- 内容：⑨ + ① + ⑥ + ⑥b + ④ + ⑦ + ⑧，共 7 条。
- 期望证据：`Gate-0 PASS：7/7 通过，墙钟 <秒数>` + 首行 `tip=<sha> tree=<tree>`。
- 实测：**热 20–22s、冷 ≈40s**（预算 60s）。
- 由 `.githooks/pre-push` 在推送前调用（启用：`git config core.hooksPath .githooks`）。

### ⑭ 验证映射与 `--affected`（受影响面的机器化；issue #292）

- **产物**：`docs/agents/verification.map.tsv` —— 「代码面 ↔ 必跑车道 / focused 用例」的**机械映射**
  （**8 列**；行数随映射面增长，别在此写死）。feature 四要素由其中**五列**承载（`Driving it with <harness>` 拆成 `lanes` +
  `focused`），逐一对齐 `docs/agents/skills/create-verification-skill` §3
  （`Sub-features` → `sub_features`；`How to get to it (user POV)` → `how_to_get_to_it`；
  `Driving it with <harness>` → `lanes` + `focused`；`Gotchas` → `gotchas`），另加三个**机械列**：
  `surface`（`--affected` 的匹配键：只允许**路径前缀**或**精确路径**，禁通配、禁 catch-all）、
  `layer`、`neg_tier`（`blast-radius` 确定性阶梯）。`how_to_get_to_it` 是**散文**、`--affected`
  **不消费它**——它服务的是「人工逐行复核」（只给路径的映射，人复核不出"这个面用户摸不摸得到"）。
- **守卫**：`tests/test_verification_map.py`（**20 例**；跑在 Gate-0 的 `guards` 车道里。编号与协议
  §8.8.9 **同源**，改一处必须两处同改）：① `git ls-files` 里**每个**被跟踪文件都被映射；
  ② 结构合法（**8 列** / layer 唯一 / 车道 id 在词表内 / focused 路径存在 / `neg_tier ∈ 1..5`）；
  ③ **每一行都承重**（删掉任一行 ⇒ 至少一个文件的受影响集合变化）；④ `focused` 必须**真跑得动**——
  pytest 目标要对盘核到 `test_*.py`（`pytest <空目录>` 会以 exit 5 收场，与 vitest 的
  `No test files found` 是同一形状的**假 FAIL**），且"哪些 focused 按设计不内联"必须在
  `test_focused_only_inlines_pytest_subsets` 里**逐个登记**；⑤ **每一行都必须列无条件车道**
  `diff-check` + `coverage`（§1 决策表第 1 行「任何文件」）——漏列会让 `--affected` 在那个面上把它们
  **静默跳过**，那不是增量而是放松；⑥ `how_to_get_to_it` 的形状**可机械判定**（要么写明「无用户入口」，
  要么引一个真实存在的仓库路径）；⑦ 自带**独立**匹配器与**独立**求值器，对**每个**文件与 `gate0.py`
  的求值**逐项相同**（map 与 `--affected` 不是两套真相）。⇒ 映射腐烂、或把非 pytest 面接上内联车道
  = **推送前就红**。
- **命令**：`.venv/Scripts/python.exe scripts/gate0.py --affected <rev>`（`<rev>` 亦可为范围 `A..B`）。
  只跑受影响车道 + 受影响 focused 用例；**默认行为不变**（不带它恒跑全部 7 车道）。
- **⚠ `focused` 的内联范围（2026-09-22 定，两条血证）**：**只有 pytest 子集内联**（`tests/**` 或 `*.py`）。
  前端 / 浏览器类（`vitest` / `e2e` / `live`）与整个 `tests/`（= `pytest-full` **本身**，子集才便宜）
  **一律只登记、不内联**，输出里逐条注明原因。血证 ①（坐标系混用）：`focused` 路径一律**相对仓库根**，
  而 vitest 的 cwd 是 `web/` ⇒ 把 `web/src` 原样当 filter 会 `No test files found, exiting with code 1`
  ——**假 FAIL**，而那次改动根本没碰 `web/`。血证 ②（潮水线以下的红）：修好过滤器后测出，**同一类干净树**
  上 `vitest run src` 的两次读数**结果不同**——一次 67 文件 1067 例中 1 例超时
  （`web/src/components/StepDetail.window.test.tsx`，6224ms，即 B-29 已知 flake），一次 **67 文件
  1067 例全绿** ⇒ 该红是**非确定性**的，前端红**结构上无法归因**到本次改动。
- **期望证据**：`受影响面（--affected …）` 块 + `Gate-0 PASS/FAIL`；`neg_tier < 4` 的层会被标 **unproven**。
- **实测（2026-09-22，最终树 `HEAD=65f8d1f0a455 / tree=3cbc12dd63f2`；`git status --porcelain` 的**已跟踪**
  部分为空，仅剩一个**非本批**的未跟踪 `.zcodeignore`）**：

  | 状态 | 改动面 | 选中车道 | 内联跑的 | 只登记不跑的 | 墙钟（Gate-0 自报） |
  | --- | --- | --- | --- | --- | --- |
  | A 后端 session | 1 文件（`session/approval.py`） | `coverage/diff-check/guards/pytest-full/ruff` | `diff-check`/`ruff`/`guards`/`coverage` + `tests/session` | `pytest-full` | **88.9s**（其中 `tests/session` 82.21s） |
  | B 前端 src | 1 文件（`web/src/**`） | `build/coverage/diff-check/oxlint/tsc/vitest` | `diff-check`/`oxlint`/`tsc`/`coverage` | `web/src`（vitest）、`build` | **12.7s** |
  | C 纯 docs | 1 文件（`review_ledger.tsv`） | `coverage/diff-check` | `diff-check`/`coverage` | — | **3.7s** |

  ⚠ **四条读数的 `coverage` 车道都是红的**，这是闸门**正确工作**的形状：它从**工作树**读台账，而本批
  自己的 10 笔提交（`d79fcba..65f8d1f`）**当时还没写进台账**（本批含代码面 ⇒ 必须走**真实审查行**、
  不能走白名单）。⇒ **本块不含任何 `coverage` PASS 的结论**（它当时就是红的）；
  落台账后**必须复跑一次**并把读数写进落点记录（判据：`python scripts/check_review_coverage.py` 退出 0）。

  ⚠ **同一台机器在本轮整体比上一轮慢**（全量 `pytest tests` 427.75s → 560.29s；A 的内联子集
  58.29s → 82.21s；`vitest` 18.88s → 28.33s）⇒ 上表是**最终树**上**同一轮**的读数，跨轮的绝对秒数
  **不可混用**；「倍数」只在同轮内可比（见下）。

  同树**全量** Gate-0 作对照：仅 `coverage` 红、其余 5 条 PASS，**17.5s**。
  ⚠ A 行比全量 Gate-0 **更慢**，这是**正确**的——全量 Gate-0 **一条测试都不跑**，而 A 真的跑了
  82.21s 的受影响子集。`--affected` 的价值**不在**"比快车道快"，而在 ① 告诉你**哪些重车道**
  受影响（A 点名 `pytest-full`，B 点名 `vitest` + `build`）② 用**受影响子集**替掉整套
  `pytest-full` / `vitest`。

- **空改动面必须 fail-closed（2026-09-22 修后重审补的牙）**：`--affected HEAD`（此时
  `git diff --name-only HEAD..HEAD` 恰为空）**修复前**会打印 `Gate-0 PASS：0/0 通过`——一个与真 PASS
  **不可区分**的绿，而这是该参数的**自然用法**。现在空面**不收敛**：打印
  「⚠ 改动面为空（该范围没有任何改动文件）⇒ **fail-closed：跑全部车道**」并**实跑全部车道**
  （同树实测——当时还是 6 条车道——`Gate-0 FAIL：5/6 通过，墙钟 16.8s`，仅 `coverage` 红）。

- **三元组对账（票面 comment 新增的 AC「map 与 `--affected` 对同一批改动给出同一组车道」）**：
  对上述三个改动面，**三路求值逐项相同**——① map 侧（`tests/test_verification_map.py::_mine_eval`，
  **刻意独立的第二实现**）② summary 侧（`gate0.affected_summary()`，`--affected` 内部真正用的那个）
  ③ CLI 侧（真跑 `python scripts/gate0.py --affected <range>` 后解析它打印的车道集合）。
  三态 `map == summary` 与 `map == CLI` **全为 `true`**（车道集合与 focused 集合都比过）；
  `unmapped` 三态**全为 `[]`**（没有路径落空 ⇒ 没有触发 fail-closed 退回）。

- **"整条重来"的对照基线（同轮、同树；口径 = 各工具**自报**耗时，不混用进程墙钟）**：全量 Gate-0
  **17.5s** + 全量 `pytest tests` **560.29s** + 全量 `vitest run src` **28.33s** ≈ **606.1s**
  （还不含 ⑩ 构建 / ⑪ e2e）。⇒ A 状态用 `--affected` 只花 **88.9s**，**约 6.8× 便宜**，
  并且它点名了唯一必须补跑的重车道（`pytest-full`）。
  全量 `pytest tests` 的权威读数用 `PYTHONPATH=` 跑（绕开 safe-delete shim——否则跑到后期会被
  `SAFE_DELETE_BULK_CONFIRM_REQUIRED` 截断、**拿不到结论行**，2026-09-22 实测踩过一次）+ `--junitxml`：
  `3103 passed, 13 skipped, 42 deselected, 13 warnings in 560.29s`，rc=0；junit 聚合
  `tests=3116 / failures=0 / errors=0 / skipped=13`。
  全量 `vitest run src`：`Test Files 67 passed (67)` / `Tests 1067 passed (1067)`，`Duration 28.33s`，rc=0
  （同类干净树上此前另有过一次 1 例超时的读数 ⇒ 见本节血证 ②，「非确定性」的结论不变）。
- **变异证明（隔离克隆 `%TEMP%\wbi_292_mut3` 里真删真改；正控 20 例全绿；每条都记「守卫 rc」+
  「直接调 `gate0.parse_map()` 的结果」）**：删 `web/src/` 整行 ⇒ **覆盖面**红（2 例）；
  加一条重复行（`docs-dup`）⇒ **承重**红（`test_every_row_is_load_bearing`）；
  把 `focused_runner` 复原成血证 ① 的写法（给 `web/**` 挑 vitest）⇒ **内联策略锁**红；
  `neg_tier` 改 9 ⇒ **阶梯值域**红。**外加本批新补的那条牙**：摘掉某行的 `coverage` ⇒
  **`parse_map` 解析期**当场 `ValueError`（`verification.map.tsv:67 缺无条件车道：['coverage']`），
  不必等 `--affected` 命中该面 ⇒ 守卫红（3 例）。克隆内逐字节还原后复跑 **20 passed**。
- ⚠ **边界**（与协议 §8.8.9 **同源**，改一处必须两处同改）：只用于**失败后的增量重跑**；
  未映射路径 ⇒ **fail-closed 退回全量**；**改动面为空 ⇒ 同样 fail-closed（不收敛成 0 条）**；
  同时给了 `--since` 与 `--affected` ⇒ **一律以 `--affected` 的范围为准**（并先印说明）；
  不得替代推送前全量 Gate-0，也不得替代集成前完整门禁（§4）。

---

### ⑮ Live Gate — 真实模型 + 生产工具的一次性工作区证据（`#307`，T2）

- **命令**：`.venv/Scripts/python.exe scripts/live_gate.py run [--scenario <id>] [--inject-failure attempt:<n>] [--skip <理由>]`
  复核：`… live_gate.py validate docs/live_gate/<目录>/evidence.json`；只探能力面：`… live_gate.py capabilities`。
- **判据是四态，不是两态**（`decide_verdict` 是纯函数，PASS 只有一条路径）：

  | 判定 | 何时 | CLI 退出码 |
  | --- | --- | --- |
  | `PASS` | **3/3 真实尝试全过**，且无注入、无替身 | 0（**只有它**） |
  | `FAIL` | 任一次不过 / 尝试数不足 / 有注入或替身（含**非内置场景**）/ 凭证扫描命中 / 工作区没被真删掉 | 1 |
  | `BLOCKED` | 缺凭证、端点全不可用、第 1 次尝试的 prepare 就不成立（含 prepare 自己抛异常）—— **不发 run** | 1 |
  | `SKIPPED` | 操作者显式 `--skip <理由>`（不得产出 PASS） | 1 |

- **证据落点**：`docs/live_gate/<UTC stamp>-<sha12>-<场景>/evidence.json` + 每次尝试的事件轨迹
  `attempt-<n>.jsonl`（**入库**：#319 与集成前重车道引用它，所以不能只留在临时目录里）。
  一次性工作区在系统临时目录（仓库**之外**），跑完销毁并**核实**（`sandbox.delete()` 之后仍存在
  就清只读位强删，`deleted` 是核实结论而非"调用过删除"）。
- **实测读数（2026-09-25，树 `HEAD=45505e6a75ae… / tree=02002825d310`）**：

  | 运行 | 判定 | 读数 |
  | --- | --- | --- |
  | 正常 | `PASS` | 3/3 PASS（13.0s / 16.0s / 12.0s），每次 6 条断言全绿：`write`/`bash`/`git_status` 真调用、`notes.txt` 内容比对一致、无悬空 `tool/call`。`validate` **24 条 0 FAIL**（`--require-pass` 退出 0） |
  | `--inject-failure attempt:2` | `FAIL` | 第 2 次受控失败、**第 1/3 次照跑**（R2：失败样本全留），原因写明"注入运行不得计入 Live Gate"。`validate` **19 条 0 FAIL** |
  | 清空 `MODEL_API_KEY` / `FALLBACK_MODEL_API_KEY` | `BLOCKED` | **零 run、零尝试、无轨迹**（配置链建不起来），前置清单点名缺哪个 key。`validate` **6 条 0 FAIL** |

  三次读数的 `sha`/`tree` 都指 `45505e6`（`evidence.json.sha` 与 `worktree.tracked_matches_head` 同源），
  即"跑过门禁的树 = 证据指向的树"。**首轮读数（`f8bb91e`）仍留在库里**（三份，`validate` 也逐条过）：
  它们是修复前那棵树的如实记录；判定语义与反篡改判据在 `45505e6` 被加严，故本票的**权威读数**是上表。

- ⚠ **与 Gate-0 的次序（实测踩过）**：证据是**未跟踪的 `*.json`**，而 `docs/gate/` 之外任何未跟踪的
  `.json` 都是 Gate-0 `worktree_divergence()` 的 `risky`（`LANE_INPUT_SUFFIXES` 含 `.json`）⇒
  **Live Gate 跑完但证据未提交时，Gate-0 会拒绝落盘读数**（拒绝是对的：那份读数会指到一棵被
  "未跟踪的车道输入"影响的树）。正确次序：跑 Live Gate → `git add docs/live_gate/…` 提交 → 再跑 Gate-0。
  （Live Gate 自己的 `worktree_proof()` **排除**自己的输出目录，所以"证据已在盘上"不会让本次运行自证不干净。）
- **落盘边界**：轨迹与 attempt 文本**落盘前**过两层处理 —— ① 凭证扫描（进程内 `SecretStr` 精确值 +
  形状层；命中就**不落盘**并判 FAIL）② 宿主绝对路径替成 `<workspace>`（`attempts[].redactions` 记形状）。
  ⚠ 轨迹是 JSONL，`cwd` 里的反斜杠是**转义形态**（`C:\\Users\\…`），逐字比对替换不到——两种形态都要替换，
  且候选**跨根按长度倒序**替换（否则短根先吃掉前缀，落盘成 `<workspace>\workspace`）。这两条都是实测踩出来的。
- **行尾说明（含一处刻意不改的边界，审查登记项）**：证据 JSONL 入库后，在 `core.autocrlf=true` 的
  clone 上检出行尾是 CRLF，但复核用的 `read_text()` 走 Python 通用换行（CRLF→LF）⇒ `events_sha256`
  比对**跨 clone 稳定**。⚠ 但**逐字节**审计（`sha256sum attempt-1.jsonl`、跨 clone 比工作树）在 CRLF
  clone 上**对不上**记录值 —— 那是 `AGENTS.md` §13.1(b) 的测量陷阱，不是篡改。脚本化审计请用
  `validate`（它按 LF 口径重算）；必须比字节时先剥 CR（`diff --strip-trailing-cr` / `tr -d '\r'`）。
  **处置：不加 `docs/live_gate/** text eol=lf`** —— 仓库行尾策略刻意保持"只钉 `*.sh` / `*.ps1` / git hook"
  （§3；历史上 `.gitattributes` 的扩大改动本身被判过范围越界），而复核链路已经跨行尾稳定，钉它只是
  让"裸字节审计"这一步也成立，收益小于改公共配置的成本。若将来有人按裸 `sha256sum` 对账并对不上，
  以本条为据（**登记项**，非新增欠账）。
- **边界**：① 需要真实 Provider 凭证与网络 ⇒ **不是**每次推送都能跑的车道，属**集成前 / 票面验收**的重车道；
  ② 不得用替身或 Fake 结果充当 Live Gate 读数（`#305` 明文）——机制用例的替身只落 `tmp_path`、只测判定语义；
  ③ 它**不替代**集成前完整门禁（§4）：本车道回答"真模型 + 生产工具这条链真的通"，不回答 lint / 类型 / 前端 / e2e；
  ④ 后续场景（#319 的五类）只需 `register_scenario` 注册，runner 与 validator 直接复用。

### ⑯ 覆盖率基线留痕与变更行棘轮（`#1499`）

- **命令**：
  - 基线留痕（只记录、不判定）：`python scripts/check_line_coverage_ratchet.py baseline
    --report artifacts/coverage.xml --out artifacts/coverage-baseline.json --scope "<测量范围>"`
  - 变更行棘轮：`python scripts/check_line_coverage_ratchet.py ratchet
    --report artifacts/coverage.xml --baseline artifacts/coverage-baseline.json --base origin/main
    [--move-only-note "<纯移动说明>"]`
- **落点**：`scripts/check_line_coverage_ratchet.py`（判据唯一实现）、
  `.github/workflows/coverage-ratchet.yml`（PR 侧执行）、`gate1.yml` / `gate-nightly.yml`
  各追加一个 `baseline` 步骤（**覆盖率命令逐字未改**）、
  `docs/agents/coverage-ratchet.whitelist.json`（盲区白名单）。设计与取舍：
  `docs/agents/1499-coverage-ratchet.md`。
- **判定**：分母 = 本次变更的**可执行行**（`src/` 下 `.py` 新增行 ∩ 报告里的可执行行），
  阈值 60% 用整数比较 ⇒ **恰好 60% 通过**；未改行 / 白名单行 / 纯移动行不进分母。
  六条机械口径的正文**只在** `scripts/check_line_coverage_ratchet.py` 的模块 docstring 写全
  （唯一事实源）；**B 案被否的理由**只在 `docs/agents/1499-coverage-ratchet.md` §2。此处都只留指针。
- **期望证据 / 退出码**：`RATCHET PASS` + `RATCHET FAIL` + `RATCHET EMPTY` 三态；
  `0` 通过 / `1` 未达标 / **`2` 不可判**（缺报告、缺基线、报告 sha256 与基线不符、基线树 ≠ 当前树、
  git diff 读不出、改了 `src/` 但报告里没该文件、`--base` 解不出、白名单不合法）。**`2` 不是绿**。
- **执行面**：`coverage-ratchet` 工作流用 **`paths` 白名单**（`src/**`、棘轮脚本、白名单文件、
  工作流自身）——不是 `e2e-smoke.yml` 的 `paths-ignore` 机制。带 paths 过滤的检查**不能**挂成
  必需状态检查（被跳过的必需检查会永久 pending，见 `e2e-smoke.yml` 文件头）；它是**非必需**检查，
  但红就是真信号，不是"可忽略"。
- **本票实测读数**（`2026-10-25`，Linux / Python 3.12.3 本机 `.venv`，`nproc=2`）：
  - 聚焦守卫 `tests/tooling/test_line_coverage_ratchet.py` + `tests/test_verification_map.py`
    = **67 passed / 墙钟 16s**（`loadavg` 1.0–1.3）。
  - 全量（沙箱 `shell/ia-test`，4 vCPU，分块串行、每块独立 basetemp 于 clone 之外）：
    31 个 `tests/<dir>` 块 + 仓根块共 32 次 `CHUNK_RC`，零收集期中断 / 零 INTERNALERROR。
    - **终态树**（HEAD `57983c8b2` / tree `62c21d225`，含与 `origin/main 7cb72258a` 的 sync merge）：
      **9414 passed / 1 failed / 156 skipped / 43 deselected**，墙钟 **775s（12.9 分钟）**。
      唯一一条红 = `tests/memory/test_writeback.py::test_late_writeback_append_cannot_resurrect_a_deleted_session`
      **既有负载敏感 flake**（基线树 `f49223ff4` 同频复现：整文件 6 轮 2 红、单测 3 轮 3 绿；
      且**本票从未碰过该文件**：`git log f49223ff4..HEAD -- tests/memory/test_writeback.py` 为空、
      该文件与 `origin/main` 逐字节相同 ⇒ 机械排除本票引入）。
      （口径修正：早先此处写的是「`git diff f49223ff4..HEAD -- src/ tests/memory/` 为空」，那句在
      读数当时的树 `62c21d225` 上成立，但第三次 sync merge `bf4fb6cf8` 已从 main 带入 `src/` 的多处
      改动 ⇒ **现在不成立**，故改为上面这条对 flake 文件本身、且至今仍成立的判据。）
    - **受影响块重验**（第三次 sync merge `bf4fb6cf8` 从 main 带入 2 个 `src/` + 2 个 `tests/` 文件后，
      按 §8.1「旧读数不传递」在新树 `745caf159` / tree `1ecb68d668` 上重跑这三块）：`tests/sandbox`
      **237 passed / 59 skipped**（84s）、`tests/tooling` **597 passed**（18s）、`tests/web`
      **1267 passed**（272s），三块 rc=0、合计 **2101 passed / 0 failed**、墙钟 **386s**。
    - 前一棵树（`1dc34195` / tree `4bdbc27c0`）：**9372 passed / 2 failed**，墙钟 **783s**。第二条红
      `test_real_ledger_passes_after_the_431_fix` 是**台账行未落的预期红**（协议 §8.2 第 4 条），
      落行后终态树复跑**已转绿**，验证了当时的定性。
  - 变异矩阵（N2–N8，七条）：**全部变红且失败集合互不相同**。另有一条**候选**护栏 N1
    （给删除行加 `--output-indicator-old`）经复审判定**不成立**：解析器只以 `+++ ` 定界、`--- `
    从不参与判断，该旗不承重 ⇒ 加它就是假守卫，故按源码事实把注释收窄，不留钉不住的断言。
    （不记成"变异存活"：候选护栏本不存在，"去掉它"的变更量为零，跑出来的绿是恒真结果。）
  - **等待代价**（AC3 末项，本行的存在理由）：本作业 = `uv sync --locked --all-extras` +
    `docker pull python:3-slim` + 全量 pytest + 覆盖率，与 `gate1.yml` 的 backend 作业同形。
    单人 PR 每碰一次 `src/**` 或 `tests/**` 就多等**一轮全量**：上表实测的 **775–783s（≈13 分钟，
    4 vCPU / 空载 `loadavg` 0.4–0.9）** 就是这轮的等待代价量级（两棵独立树的两次实测，差 8s 属抖动）；同机有别的 agent 并发时实测被拖到
    **22 分钟**并因根盘写满（ENOSPC）失败重跑过一次。引用时连同来源与负载一起给，别只抄数字。
  - 工作流**未**在 GitHub 上跑过（开 PR 后才有第一次 CI 读数），本地不以任何方式冒充 CI 读数。

---

## 3. 本机环境（WorkBuddy 沙箱）的跑法差异

| 现象 | 原因 | 正解 |
| --- | --- | --- |
| `npm` / `npx` 秒退，退出码非 0，日志十几字节乱码（GBK 读出来是"拒绝访问。"） | 沙箱把 `cmd.exe` 拉黑，任何 `.cmd` / `.bat` 入口都起不来 | 直接调包的 `.js` 入口：`node node_modules/<pkg>/…`（见 §2 各条） |
| 脚本里 `dirname` / `wc` / `comm` / `grep` / `sort` / `mktemp` 全 `command not found` | bash shim 的 **PATH 里没有** coreutils（**不是不存在**） | 用 python 或 `git` 子命令。跑 `.sh` 时：把 `<PortableGit>/usr/bin` 加进 PATH，并**用全路径 bash**（`"…/PortableGit/…/bin/bash.exe" scripts/x.sh`）——直接写 `bash` 在部分调用上下文里会落到被安全策略拦下的 WSL 通道（实测 `PROGRAM BLOCKED … wsl.exe`），与脚本本身无关 |
| 全量 pytest 后期若干 `tests/evaluation/*` "随机"失败 | safe-delete shim 的跨测试删除配额 | `./scripts/run_tests_clean.sh`（清空 `PYTHONPATH`） |
| `os.symlink` 静默 no-op（不抛异常、不创建） | 沙箱文件保护 | 相关用例先探针再归因，别当成自己改出来的 bug |
| 分钟级脚本被 SIGTERM、且重定向文件是空的 | 前台跑长任务 + stdout 块缓冲 | 长跑放后台跑（`run_in_background`），或先落盘再读 |
| MSYS（Git Bash）里 `ln -s <目录> <名>` 变成**整树深拷贝**而非链接 | MSYS 对目录默认不做符号链接（无 `winsymlinks` 特权时退化为复制） | 借用另一 checkout 的 `node_modules` 等大目录用 junction：`cmd //c mklink //j <名> <目标>`；用完 `rmdir <名>` 只删链接本身。删前核实它是 junction 不是真目录（2026-10-25 实测 `ln -s` 复制了整个 `node_modules`，删起来又慢又有误删原件风险） |

`.gitattributes` 钉住 `*.sh` 的 `eol=lf` 与 `*.ps1` 的 `eol=crlf`（**不是**都 `lf`——2026-09-22 两轴审查指出此处笔误）；**无扩展名的 git hook**（`.githooks/pre-push`）
2026-09-22 已单独加规则——否则 `core.autocrlf=true` 会把它检出成 CRLF，`exit 1\r` 这种行直接坏掉。

---

## 4. Gate-0 与完整门禁的边界（别把前者当后者）

- Gate-0 **只覆盖机械可判项**（§2 的 ⑨①⑥⑥b④⑦⑧）。它**不覆盖**：② 后端全量测试、
  ⑤ vitest 全量、⑩ 构建、⑪ e2e、以及**任何语义 / 规格 / 边界 / 权限**问题。
- Gate-0 **推送前不做按路径跳过**：全量 7 车道 ≈20–40s，已满足预算；"按改动路径跳过某条车道"属于
  放松（跨层影响难以穷举），机制上没有必要。改动面只作信息展示。
- ⚠ **上面那条的适用范围被收紧（2026-09-22，issue #291）**：它**只**对**本节这 7 条机械车道**
  （`diff-check` / `ruff` / `oxlint` / `tsc` / `stylelint` / `guards` / `coverage`）成立——理由是它们耗时已被实测
  （20–22s 热 / 36–45s 冷）、且判定是机械的。**不得**据此认为"完整门禁与 e2e 也可以按路径跳过"：
  **不在 Gate-0 里的那几条（②③⑤⑩⑪）**是长耗时的那批（② 后端全量 pytest 是分钟级；③⑪ 本文件无耗时读数；⑤ 标注十秒级、⑩ 标注秒到十秒级，两者均未在本批实测；⑫ 真机验收属人工车道，无耗时读数），且它们的受影响面**不由人当场划集合**（那正是放松的入口），只能来自机械可复核的
  映射（协议 **§8.8.2 INV-1 / §8.8.3 边界表 / §8.8.9**；映射**已机器化**，见 §2 ⑭）。
- **`--affected <rev>` 的边界（issue #292 **已落地**，见 §2 ⑭）**：它**只**用于**失败后的增量重跑**，既不得替代
  **推送前全量 Gate-0**（推送前恒跑全部 7 条），也不得替代**集成前完整门禁**（协议 §8.8.4 第 1 行）。改动面里出现**未映射路径** ⇒ **fail-closed 退回全量**；**改动面为空**（如 `--affected HEAD`）
  ⇒ **同样 fail-closed、不收敛成 0 条**（`0/0 通过` 与真 PASS 不可区分）；同时给 `--since` 与
  `--affected` ⇒ **一律以 `--affected` 的范围为准**（并先印说明）；`neg_tier < 4` 的层会被标 **unproven**，**依据 unproven 主张跳过任一条车道必须在台账 / 落点记录里写明**。
- `pre-push` hook **是本地便利，不是安全边界**：`git push --no-verify` 可绕过；
  `core.hooksPath` 是**本地配置**、不随仓库分发 ⇒ **别的 clone 没启用就等于没有**。
  所以它取消不了两轴独立审查。**服务端 CI 自 2026-09-26 起已存在**：`.github/workflows/gate0.yml`
  在 PR 上跑**同一份** `scripts/gate0.py`，并把 `gate0` 挂成 `main` 的**必需状态检查**
  （`enforce_admins` 为真、无旁路主体）⇒「忘了跑」与「本地 `--no-verify`」两条路径已封死，
  直推 `main` 会被服务端拒绝（`GH006`）。**但它仍取消不了两轴独立审查**，也**挡不住闸门自己的
  输入**（改该工作流 / `scripts/gate0.py` / `scripts/check_review_coverage.py` / 台账的 PR，
  其改动会被执行、且仍报出一个叫 `gate0` 的绿检查）。完整边界见该工作流头部注释。
- **fail-closed**：任何车道"工具缺失 / 超时 / 无法执行"一律算**失败**，不算"跳过"、不算通过
  （沿用覆盖闸门"核对不了就不放行"的口径）。

---

## 4.1 Flake 的两条死规矩（issue #1338 改动 2）

台账：**`docs/flake-ledger.md`** —— flaky 测试的**唯一登记处**。准入判据 F1–F5
（具名+签名+触发命令+树 SHA 且读数落盘 / 同树隔离重跑 ≥2 次全绿 / `git diff` 与失败 spec
零文件交集 / 基线对照 / 首次即登记且累计 ≥2 次未修则移出必需路径并开票指派 owner）
**缺一不放行**；未登记的偶发红按真 bug 处理。

1. **已登记 flake 不阻塞合并，只进 nightly。** nightly 已覆盖全量
   （`.github/workflows/gate-nightly.yml`，本票**不改**该工作流）；"移出必需路径"只是把它从
   **PR 必需路径**上摘下来，nightly 仍跑它。"移出必需路径"的载体 = 台账登记 + **§2 车道清单
   里该用例标注"走 nightly"**，由执行器在**台账 PR 里一并改**（本票只建台账与规则，尚无用例被移出）。
2. **「复跑转绿」四字不许作为唯一归因。** #1298 的 5 条正是因此被复核打回——复跑转绿只说明
   "这次没复现"，说明不了"不是本次改动引入的"；归因必须落在 F1–F5 的证据上（§5 第 5 条
   "不要用失败总数归因"同源）。

与 **#1292**（e2e 既有红跟踪票）**互补**：F4 判定为"既有红"的条目走 waive + 开票路线、
**不登记为 flake**；#1292 的条目在台账建成后**可迁移**进 `docs/flake-ledger.md`（迁移时按
F1–F5 补齐证据）。

---

## 5. 读数纪律（协议 §7 / §8 的机械要求）

1. **任何门禁读数必须能指到它跑在哪棵树上**：记 sha **与** `git rev-parse <sha>^{tree}`。
   Gate-0 首行就打印这两项。
2. **不跨批沿用读数**；不传递来源树不明的读数（协议 §8.7）。
3. 例外通道：集成前先比 `HEAD^{tree}`——两 clone tree 相同即证明"跑过门禁的树 = 被集成的树"，
   不必重复跑全量（协议 §7 第 8 条）。
4. 失败时**只重跑失败的那条**（`--only`），不整条流水线重跑；整票级的受影响重跑用 `--affected <rev>`
   （见 §2 ⑭），但**它标出的 `unproven` 必须一并写进读数**。
5. 不要用"失败总数"归因：沙箱负载下非确定性，只看**失败集合差集**。

---

## 6. #933 实测记录（本 worktree、Linux、`1beb8d31` 基线）

`2026-10-10` 本机（`~/workspace/intelligence-agent-wt/933-storage`）实测：**Gate-0 的 6 条车道里
`oxlint` / `tsc` 跑不动**——它们的输入是 `web/node_modules`，而 worktree 是 `git worktree add` 出来的、
**没有** `node_modules`（本机 `node` / `npm` / `pnpm` 都在，但装依赖会污染主工作树，见协议 §8.1 第 6 条
的隔离要求）。⇒ 本票的 Gate-0 读数只覆盖 `diff-check` / `ruff` / `guards` / `coverage` 四条，
`oxlint` / `tsc` **如实标注 blocked（本机无 `web/node_modules`）**，由协调员在云端沙箱补跑
（`docs/agents/verification.md` §5 的沙箱说明）。本节只记这一次的事实，不改任何门禁口径。

---

## 7. 单测超时（#1514，并入 #1515）

**机制**：不装 `pytest-timeout`（票面禁自动新增依赖；已查未装）。用 stdlib
看门狗：`tests/conftest.py::pytest_runtest_protocol` 包住 setup+call+teardown，
每用例起一个 `threading.Timer`；到点写 nodeid + 全线程栈（`faulthandler`）
到真实 stderr fd（`os.dup` 的副本，因 pytest 做 fd 级 capture），然后
`os._exit(1)`。语义 = `pytest-timeout` 的 `thread` 方法：**超时终止整个进程，
teardown 可能不跑，后续用例不继续**；换来的是“退出码可靠非零 + 立即归因”。
不要把这条理解成“超时后 suite 照常继续”——那是 `signal` 方法的语义，
本机制不承诺。

**平台适配（#1515 AC1）**：`signal` 方法依赖 `signal.setitimer` + `SIGALRM`，
二者在 Windows 上**不存在**（Python 文档：`SIGALRM` 仅 Unix）⇒ 要在 Windows
开发者机上同样生效，只能选 **Timer 线程**法（本机制），这是选型的硬约束，
不是风格偏好。代价是超时点只能终止整个进程（见上段），无法像 signal 法那样
只打断当前用例。

Windows 可复跑命令（PowerShell，仓库根；`.venv\Scripts\python.exe`）：
`$env:PYTHONUTF8=1; .venv\Scripts\python.exe -m pytest tests\test_per_test_timeout.py tests\test_pytest_deadline.py -q -p no:randomly --basetemp=$env:TEMP\pptt`
期望 **14 passed**（`tests/test_per_test_timeout.py` 13 + `tests/test_pytest_deadline.py` 1；Linux 实测；Windows 见下 GH runner 读数，真机仍未取证）；超时归因探针在输出里给出 `[test-timeout] <nodeid> 超过 Ns 未返回（reason）`。
**读数状态：GH `windows-latest` runner 实测（2026-12-27 00:12 CST / 2026-12-26T16:12Z UTC，run [`51973432600`](https://github.com/EricKingWhy/intelligence-agent/actions/runs/51973432600)，head `9e7e28521`，artifact `a1-stdout.txt`/`a1-stderr.txt`/`a1-rc.txt`）**——`14 passed in 28.09s`，rc=0，stderr 空；环境 GH `windows-latest`（Windows Server 2025 Datacenter 10.0.26100，ImageOS `win25-vs2026`，ImageVersion `20261213.340.1`，Python 3.13.17，pytest 9.1.1；详见 artifact `00-env.txt`）；读数与完整 run 日志落盘 `~/workspace/ticket-1747/windows-evidence/run-51973432600/`；受控挂死探针（2s，单独命令）stderr 原文含 `[test-timeout] test_probe.py::test_workflow_probe_hangs 超过 2s 未返回（workflow 受控挂死探针）` 且 rc=1（artifact `b-probe-stderr.txt`/`b-probe-rc.txt`）。**Windows 真机仍未取证**（本仓 Windows 作业 `mm08-windows-verify.yml` 等不跑后端 pytest，该命令仍可在 Windows 真机复跑）。

**不可共存**：本机制名义上复用 pytest-timeout 的 ini/marker 名（`test_timeout`），
二者不可共存——`parser.addini` 重复注册是静默覆盖、无告警；装 pytest-timeout
前须先移除本机制。

**孤儿子进程（#1702，登记制）**：`os._exit` 不跑 teardown，所以超时点必须在
退出前自己收拾已登记的外部子进程，不能指望 teardown 或 CI job 兜底。机制在
`tests/conftest.py`：`_SubprocessTable` + `track_subprocess` 夹具 + `_abort` 里的
终止调用。边界与数值如下。

- **只管已登记项**：注册表只记测试代码显式登记过的 `Popen`；未登记进程一律不碰，
  也不做进程树扫描。这是刻意的范围收敛，不是遗漏。
- **spawn 前置契约**：POSIX 上子进程必须 `start_new_session=True` 启动（自成会话 /
  进程组）。登记时读 `os.getpgid(pid)`；若它等于 pytest 自身的组（`os.getpgid(0)`），
  **拒绝登记**并往真实 stderr fd 写一条 `[test-subprocess] 拒绝登记 …` 告警——
  对同组 pid 做 `killpg` 会把 runner 自己一起杀掉。既有反例
  `tests/host_service/test_serve_subprocess.py::_spawn_serve`（不带 `start_new_session`）
  因此**不能**登记，仍走它自己的 `_terminate`。
- **登记表生命周期**：`pytest_runtest_protocol` 进入时换新表，正常结束（含失败、
  skip）只清空不终止。跨用例不串扰：前一用例的登记项不会活到后一用例的 abort。
- **终止语义**：POSIX 先 `killpg(pgid, SIGTERM)`，宽限 **2.0s**（轮询 `poll()`），
  宽限后**不以 leader 是否存活为条件**——只要 `killpg(pgid, 0)` 探测到组内还有成员
  （忽略 SIGTERM 的后代常见于此）就补 `killpg(pgid, SIGKILL)`，再等 **1.0s** 回收；
  按组收，所以**同一进程组内的后代一并终止**。Windows 走 `taskkill /T /F /PID`
  （`subprocess.run`，timeout 取 `min(10, 剩余预算)`），rc≠0 且进程仍存活、或抛
  `OSError`/超时，都记 `[test-subprocess]` 日志并回退 `process.kill()`，随后同样等
  `min(1.0s, 剩余预算)` 回收。
- **有界与 best-effort**：整张表的总预算是 **5.0s**，到点放弃剩余条目并记日志；
  单条内的每次等待都按剩余预算截断，所以 Windows 分支也不会单条突破总预算。任何
  `ProcessLookupError` / `PermissionError` / 超时都只往真实 stderr fd 写一条
  `[test-subprocess]` 日志（带 nodeid 与失败原因），继续处理下一个，绝不抛出，
  也绝不阻止 `finally` 里的 `os._exit(1)`。已退出 / 查无此进程视为成功。
  登记侧同样可归因：pid 非法、进程已退出、读进程组失败、与 pytest 同组，四种拒绝
  各写一条 `[test-subprocess] 拒绝登记 …`。
- **顺序**（AC1）：写 nodeid + `faulthandler` 全线程栈 → 终止登记表内全部子进程 →
  `finally: os._exit(1)`。
- **不承诺**：`setsid` 另起会话、脱离进程组的后代（#549 SB-02 的 killpg 盲区）不在
  本机制承诺内；根治需要 cgroup / namespace，另票评估。xdist 下每个 worker 进程
  有自己的注册表，语义不变。
- **与 #1534 的分工**：#1534 只做 fixture 自身的 teardown 回收（正常返回 / 启动失败 /
  端口占用路径）；超时触发后 watchdog abort 路径的回收归 #1702，即本节。

回归锁：`tests/test_per_test_timeout_subprocess.py`（孤儿终止、同组后代、忽略 SIGTERM
的后代、注册/注销、重复终止幂等、未登记不受影响、跨用例不串扰、正常结束只清表不杀、
并发登记/注销、同组
拒绝登记），全部
走父进程 harness——触发超时的进程已被 `os._exit(1)` 打死，进程内断言没有意义。

Windows 手工复跑（PowerShell，仓库根；`.venv\Scripts\python.exe`）：
`$env:PYTHONUTF8=1; .venv\Scripts\python.exe -m pytest tests\test_per_test_timeout.py tests\test_pytest_deadline.py tests\test_per_test_timeout_subprocess.py -q -p no:randomly --basetemp=$env:TEMP\pptt`
期望 `13 + 1 + 10 = 24 passed`。其中「同组后代」「忽略 SIGTERM 的后代」「拒绝登记」
三条用例带 `sys.platform == "win32"` 早退（Windows 无 POSIX 进程组语义）；Windows
侧的终止路径含 `taskkill /T /F`；GH `windows-latest` runner 上三文件 24 passed（该 `taskkill /T /F` 分支已执行；3 条 POSIX 进程组用例按设计早退），真机仍未取证。
**读数状态：GH `windows-latest` runner 实测（2026-12-27 00:12 CST / 2026-12-26T16:12Z UTC，同上 run [`51973432600`](https://github.com/EricKingWhy/intelligence-agent/actions/runs/51973432600)，head `9e7e28521`，artifact `a2-stdout.txt`/`a2-stderr.txt`/`a2-rc.txt`）**——`24 passed in 36.25s`，rc=0，stderr 空；环境同上一块（Windows Server 2025 Datacenter build 26100 / Python 3.13.17 / pytest 9.1.1；`00-env.txt`），读数落盘 `~/workspace/ticket-1747/windows-evidence/run-51973432600/`；**Windows 真机仍未取证**。

**默认值**：`pyproject.toml` `[tool.pytest.ini_options]` 里 `test_timeout = "300"`。
实测依据（2026-11-07，Gate-1 与 Windows venv；2026-11-09 补本机 Linux 读数）：
- Gate-1 run `42253777049` 的 JUnit 报告覆盖 10,018 个测试；最长单条 91.12s，次长 26.16s。
- **本机 Linux 慢盘同一用例实测 427–556s（3 次有落盘日志，2026-11-09/11-14，
  `--durations=1`）：426.93s / 468.36s / 555.78s** ⇒ 默认 300s 在慢盘上**会误杀**该用例，
  600s 例外确有必要；但按最慢的 555.78s 算余量只有约 **1.08×**（按 426.93s 算约 1.4×）——
  **600s 在慢盘上只是勉强够用**，没有安全余量，再慢就会触发看门狗整场终止。
  只引用有日志的读数：此前的 409.31s / 418.11s 无落盘日志，已删。
- Windows 上 295.12s 为**单机手测读数、无落盘日志**（`grep -rn 295.12` 只命中散文），
  600s 相对它是约 2 倍余量。
- 默认 300s 约为 Gate-1 最长单条的 3.3 倍（CI 机器口径；不要把它当成所有机器都成立）。
复跑命令（重测耗时）：`pytest --durations=10`（全量）或
`pytest tests/workspace/test_workspace_index.py --durations=5`。

**例外**：逐用例放宽使用 `@pytest.mark.test_timeout(seconds, reason=...)`。`seconds` 必须是正有限数，`reason` 必须非空；不允许用 `0` 或无穷值关闭看门狗。
**ini 键同样被拒**：`-o test_timeout=0` / `inf`（及 `nan`、负数）在收集期报
`UsageError: … test_timeout 必须是正有限数`，rc=4，**整个 session 收集失败**而不是单条失败——
这是对旧语义（`0 = 不设上限`）的有意反转（向后不兼容，已登记于 PR 的 Merge Danger）。
非数字（如 `-o test_timeout=abc`）报「秒数必须是数字」。两条都有探针锁住
（`tests/test_per_test_timeout.py::test_ini_zero_or_inf_cannot_disable_the_watchdog` 等）。
**反选 / 跳过不豁免**：`_effective_timeout` 在 `pytest_collection_modifyitems` 里对**全部**
已收集条目预校验，因此 `-m "not integration"` 反选的条目若 marker 写坏照样 rc=4
（fail-closed：marker 写错就是代码缺陷）。回归锁：
`tests/test_per_test_timeout.py::test_bad_marker_is_rejected_even_when_deselected`。
`@pytest.mark.skip` 的条目仍会被 `pytest_runtest_protocol` 求值（skip 在 setup 期发生），
故没有单独的收集期探针。
正常慢用例（fsync 密集、Windows、真实容器）按基线加理由放宽，**不为过门削弱
持久化断言**；不得批量放宽。
当前 `tests/workspace/test_workspace_index.py::TestHeaderReader::test_does_not_read_event_bodies` 使用 600s 例外：
本机 Linux 慢盘 426.93s（2026-11-09 实测）、Gate-1 Linux 91.12s、Windows 手测 295.12s（无落盘），理由写在 marker 中。新增例外时同步更新本节。

**与 CI job 30 分钟上限的区别**：job 上限只保证“整套最终会结束”，挂死的
单测要等 30 分钟才收场且无法归因到 nodeid。单测超时把归因点提前到具体
nodeid（超时点即打印 nodeid + 全线程栈），不等 job 上限。
