#!/usr/bin/env python3
"""gate0.py —— 推送前的快速门禁（Gate-0）。预算目标：**墙钟 ≤60 秒**（目标，非硬约束；超了只告警，不把「慢」伪装成「失败」）。

## 它解决什么

SDD 的完整门禁（后端全量 `pytest` + 前端 `tsc/vitest/oxlint/playwright/build`）一次是
**分钟到十几分钟级**。问题是"改一个简单小功能也要等一小时"——其中大量时间花在**与本次改动
无关**的检查上。Gate-0 不是要取代完整门禁，而是把**廉价、机械、必判**的那部分提前到**推送前**：

与"整棵冻结树全量测试"无关，只跑能在几十秒内跑完、且**结果可机械判定**的车道（见 `LANES`）。

## 它**不是**什么（读这段，别误解）

- **不是安全边界**：pre-push hook 本地可 `--no-verify` 绕过，也不影响别的 clone（启用靠本地
  `git config core.hooksPath .githooks`，该配置**不随仓库分发**）。它挡的是"忘了跑"，不是"故意绕过"。
- **不取代** `AGENTS.md` §14.10 的集成前完整门禁，也不取代两轴独立审查。
- **默认不做按路径跳过**：不带 `--affected` 时恒跑全部 7 车道（实测约 **20–22s（热）/ 36–45s（冷）**，
  2026-09-22 读数），已满足预算；改动面只作**信息展示**，不影响跑什么。按改动路径跳过某条车道属于**放松**
  （跨层影响难以穷举）⇒ 所以它是一个**显式 opt-in**、且**不用于推送前**（见下一条）。
- **`--affected <rev>`（issue #292）**：读 `docs/agents/verification.map.tsv`（代码面 ↔ 必跑车道的**机械映射**），
  由 `rev..HEAD` 的改动面算出**受影响集合**，只跑集合内的车道 + 受影响 focused 用例。
  **边界（与 `docs/agents/verification.md` §4 一致）**：它**只**用于**失败后的增量重跑**；
  **不得**替代**推送前全量 Gate-0**（pre-push 恒不带 `--affected`），也**不得**替代**集成前完整门禁**
  （协议 §8.8.4 第 1 行）。改动面里出现**未映射路径**时 **fail-closed**：退回全量并打印出来。
  输出会标出每层在 `blast-radius` 确定性阶梯上的级别；**< 4 的一律标 `unproven`**。
- **产生读数（issue #293）**：默认把本次读数落盘到 `docs/gate/<head sha>.json`（`sha` +
  `git rev-parse <sha>^{tree}` + 每车道结论 + 墙钟 + 工具版本）。**它是门禁读数的唯一来源** ——
  集成前的读数一律引用该文件，**不从终端输出手抄任何数字**（#213 的事故成因就是手抄 fixed point
  错一格 ⇒ 静默豁免一票，没有任何东西会报错）。
  · 只想看一眼、不想动工作树 ⇒ `--no-record`；`.githooks/pre-push` **恒带** `--no-record`
    （否则推送那一刻会在工作树里留下一个未提交的读数文件，把刚收干净的树弄脏）。
  · **只有裸全量运行落盘**：带 `--since` / `--only` / `--affected` 的一律不落盘 —— 它们是
    「推送范围 / 单车道 / 受影响面」的**局部**读数，写进同一个 `<sha>.json` 会把该树的**全量**
    结论覆写成只剩一条车道（`--replay` 还得依赖那个 `<rev>` 仍然存在）。
  · **落盘失败 = FAIL**（fail-closed）：读数的唯一来源写不出来 ⇒ 这条"通过"不可引用。
  · **工作树偏离 `HEAD` = 拒绝落盘并 FAIL**：7 条车道是在**工作树**上跑的，而读数只能记 `HEAD` 的
    `sha` / `^{tree}`；两者不一致时写出去，这份读数就指到了一棵**没被测过的树**（§8.7 第 3 条）。
    判据**不看单一 `git status` 的脸色** —— 它受本地 config 影响、且对 `assume-unchanged` 完全失明
    （两种绕过都被 R1 实测复现过）。三条独立判据：① 追踪文件偏离（显式带 `--untracked-files=all`）；
    ② `assume-unchanged` / `skip-worktree` 位（单独查 `git ls-files -v`）；③ 未跟踪文件里**后缀命中
    车道输入**的（`LANE_INPUT_SUFFIXES`）。其余未跟踪文件（本仓稳态就有 `?? .zcodeignore`）**如实
    记进读数的 `worktree.untracked`**、不据以拒绝 —— 否则一个与车道无关的未跟踪文件会把「读数的
    唯一来源」永久卡死。只想看结果、不想先提交 ⇒ 加 `--no-record`。
  · `--replay <file>` 按落盘里的 `argv` / `cwd` / `env` **原样重跑**并比对判定（墙钟不参与），
    让"落盘 JSON 可独立复核"成为机械判据而不是人眼比对。
  ⚠ 它只覆盖本脚本的**这 7 条机械车道**，**不是** `AGENTS.md` §14.10 的完整门禁 ——
  JSON 的 `scope.does_not_cover` 如实列出没跑的重车道。

## 用法 / 退出码

    python scripts/gate0.py                    # 跑全部车道（默认）；0 = 全绿，1 = 有失败或工具缺失
    python scripts/gate0.py --since <rev>      # 额外检查 <rev>..HEAD 的空白/冲突标记，并报告改动面
    python scripts/gate0.py --affected <rev>   # 只跑 <rev>..HEAD 改动面**受影响**的车道 + focused 用例
                                               # （`<rev>` 也可写成范围 `A..B`；仅用于失败后的增量重跑；
                                               #  未映射路径 ⇒ fail-closed 全量）
    python scripts/gate0.py --only ruff        # 只重跑一条（失败后增量验证用，别整条流水线重跑）
    python scripts/gate0.py --no-record        # 不落盘读数（只看一眼；pre-push 恒带它）
                                               #   带 --since/--only/--affected 时本来就不落盘
    python scripts/gate0.py --replay <file>    # 独立复核：原样重跑落盘里的命令，比对判定
    python scripts/gate0.py --list             # 列车道名

**fail-closed**：任何车道因"工具缺失 / 超时 / 无法执行"而没能得到结论，一律算**失败**，
不算"跳过"，不算通过（沿用 `check_review_coverage.sh` 的"核对不了就不放行"口径）。
"""

from __future__ import annotations

import ast
import functools
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from datetime import datetime, timedelta
from typing import Literal, NamedTuple

REPO_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WEB_DIR = os.path.join(REPO_ROOT, "web")

#: 单条车道的墙上限。不是预算（预算见 `GATE0_BUDGET`），而是"卡死也要有个结论"的兜底：
#: pre-push hook 里挂死会让人推不动代码，超时按失败处理并打印出来。
LANE_TIMEOUT = 300.0

#: 预算目标（墙钟秒）。**目标而非硬约束**：超了只打印告警，仍按各车道的真实退出码判定。
#: 原因：把「超预算」等于「失败」会把环境负载导致的慢误判成代码问题，与本项目「不做假绿灯」同理。
GATE0_BUDGET = 60.0

#: `guards` 车道的用例清单。六类机械守卫，各自守一个**跨面**的不变量。**本清单是唯一真值**；
#: 逐条的判据 / 证据 / 实测读数见 `docs/agents/verification.md` §2 ⑦（此处只写「守什么」，
#: 不复述机制 —— `AGENTS.md` §16.1）：
#:   ① 生成物同步：`src/.../event.py`（词汇唯一真值）↔ `web/src/generated/event-types.ts`
#:      ↔ `tui/src/generated/event-types.ts`（#1498：TUI 产物落在 tui 包内）↔ `docs/EVENT_VOCABULARY.md`。
#:   ② 验证映射：`docs/agents/verification.map.tsv` 必须覆盖**全部被跟踪文件**、车道 id 合法、
#:      focused 路径存在，且**每一行都承重**（删掉任一行都会有文件的受影响集合变化）⇒ map
#:      不能悄悄腐烂。
#:   ③ 索引可执行位 ⇔ shebang（P0-2）：把 `ruff` 的 `EXE001`（只在 Unix 生效）机械地补回本地
#:      —— 读索引模式与 blob 头部，不依赖工作树权限、也不依赖 `core.autocrlf`。
#:   ④ 收据锚点（#1662）：`_RECEIPT_BOOTSTRAP_SHA` 解析得出、是 HEAD 的祖先，且**每一棵带着
#:      这个常量的树都拿得到该锚点**（常量与锚点一起传播）—— 否则那棵树的 receipt-present
#:      整体归零（fail-open）。
#:   ⑤ PR e2e 选测（#1500）：常驻 14 支不因相关性算法消失（`ALWAYS` 行）、`web/src/**` 的
#:      未映射产品文件 fail-closed、workflow 不写死 spec 且保留 `paths-ignore: ['docs/**']`。
#:   ⑥ CI 3.14 验证（#1745）：`gate0.yml` 的 job 仍只有 `gate0`、`name: gate0`、无 `strategy.matrix`
#:      （分支保护必需检查名不被矩阵后缀打散）；`gate1.yml` 有独立 `backend-py314`（Python 3.14）
#:      全量 pytest job，且既有 `backend` 仍钉 3.13 + 原有覆盖率命令。
#: 车道描述里的「（N 文件）」由 `tests/test_exec_bit_matches_shebang.py` 与
#: `docs/agents/verification.md` §2 ⑦ 两侧对账（改一处忘另一处会红）。
GUARD_TESTS = (
    "tests/test_event_types_generated.py",
    "tests/test_event_vocabulary_generated.py",
    "tests/test_verification_map.py",
    "tests/test_exec_bit_matches_shebang.py",
    # #1662：锚点常量与锚点必须一起传播，否则 receipt-present 对整棵树静默 fail-open。
    "tests/tooling/test_gate0_bootstrap_anchor.py",
    # #1500：PR e2e 选测的守卫（常驻集不消失 / 未映射产品面 fail-closed / workflow 不写死 spec）。
    # 与 `tests/test_verification_map.py` 同类（映射类不变量），故同在必需门禁里跑。
    "tests/tooling/test_e2e_scope.py",
    # #1745：CI 3.14 验证守卫（gate0 必需名/单 job 不变 + gate1 独立 3.14 job + 3.13 作业不被动）。
    "tests/tooling/test_ci_python314_validation.py",
)

#: 代码面 ↔ 必跑车道的机械映射（issue #292）。`--affected` 读它；`tests/test_verification_map.py` 守它。
MAP_PATH = os.path.join("docs", "agents", "verification.map.tsv")

#: 门禁读数的落盘目录（issue #293）：`docs/gate/<sha>.json`。
#: **集成前读数的唯一来源**（协议 §7 第 8 条 / `AGENTS.md` §14.10 指向这里）⇒ 必须落进版本控制。
GATE_DIR = os.path.join("docs", "gate")

#: 映射表的**列名（顺序即列序）**。`MapRow` 按位置解包，`parse_map` 用它校验列数。
#: 前四列里的后四者逐一对齐 `docs/agents/skills/create-verification-skill` 的 feature 四要素
#: （`Sub-features` / `How to get to it (user POV)` / `Driving it with <harness>` / `Gotchas`），
#: `surface` / `layer` / `neg_tier` 是给脚本消费的机械列（详见表头注释）。
COLUMNS = ("surface", "layer", "sub_features", "how_to_get_to_it",
           "lanes", "focused", "neg_tier", "gotchas")

#: 车道 id 词表（`docs/agents/verification.md` §2）：Gate-0 能跑的 7 条 + 重车道。
#: ⚠ 这是**唯一真值**，`parse_map` 用它做 fail-closed 校验（map 里写错一个车道 id ⇒ 解析期就报错，
#: 而不是等到 `--affected` 静默少跑一条）。`tests/test_verification_map.py` 另存一份**独立副本**——
#: 那是刻意的交叉对账（与它那份独立匹配器同理），不是可以合并的重复。
GATE0_LANE_IDS = ("diff-check", "ruff", "oxlint", "tsc", "stylelint", "guards", "coverage")
# Frozen compatibility shape for receipts created before the stylelint lane was added.
_GATE0_LEGACY_LANE_IDS = ("diff-check", "ruff", "oxlint", "tsc", "guards", "coverage")
_GATE0_RECEIPT_LANE_MANIFESTS = (
    frozenset(GATE0_LANE_IDS),
    frozenset(_GATE0_LEGACY_LANE_IDS),
)
HEAVY_LANE_IDS = ("pytest-full", "pytest-clean", "vitest", "build", "e2e", "live")
LANE_VOCAB = (*GATE0_LANE_IDS, *HEAVY_LANE_IDS)

#: **无条件车道**：`docs/agents/verification.md` §1 决策表第 1 行「任何文件」都要跑这两条。
#: 映射表**每一行**都必须列它们（守卫会打红）——否则 `--affected` 会在那个面上把它们**静默跳过**，
#: 那不是"增量"，那是放松。记成常量是为了让这里也能自证意图。
UNCONDITIONAL_LANES = ("diff-check", "coverage")

TAIL_LINES = 30  # 失败时打印的输出尾部行数（够看清红在哪，又不淹没结论）


def _venv_file(*candidates: str) -> str | None:
    for rel in candidates:
        path = os.path.join(REPO_ROOT, rel)
        if os.path.isfile(path):
            return path
    return None


def venv_python() -> str | None:
    return _venv_file(".venv/Scripts/python.exe", ".venv/bin/python")


def venv_exe(name: str) -> str | None:
    """优先仓库 `.venv`（项目自己的工具链），退回 PATH。"""
    found = _venv_file(f".venv/Scripts/{name}.exe", f".venv/bin/{name}")
    return found or shutil.which(name)


def _utf8_stdio() -> None:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace", newline="\n")


def git(*args: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", *args], cwd=REPO_ROOT, capture_output=True, text=True,
        encoding="utf-8", errors="replace", check=False,
    )


def _git_env_clean(env: dict | None) -> dict:
    """剥掉继承的 GIT_*：车道子进程的 git 一律靠 cwd 解析仓库，不需要任何继承值。

    pre-push hook 上下文里 git 会注入 GIT_DIR（linked worktree push 时是**绝对路径**）
    等变量；guards/focused 等车道里的嵌套 git 测试继承后会把 tmp 仓库操作劫持到外层
    仓库（#668：伪红 + 共享 config 被翻 core.bare + 分支被提交垃圾 commit）。剥离对
    正常运行是恒等变换（无 GIT_* 可剥）；gate0 自身对真实仓库的 `git()` 探针不经此路径。
    """
    base = dict(os.environ if env is None else env)
    return {k: v for k, v in base.items() if not k.startswith("GIT_")}


def _receipt_lane_env(extra: dict | None) -> dict:
    """`--replay` 复核路径的车道 env：落盘 env 叠在父环境上，同过 `_git_env_clean`。"""
    return _git_env_clean(dict(os.environ, **(extra or {})))


class ReceiptCheckResult(NamedTuple):
    ok: bool
    detail: str
    warn_only: bool
    status: Literal["clear", "violations", "attested", "error"]


class Lane:
    """一条车道：名字 + 说明 + 怎么跑。`argv is None` 表示"跑不了"（fail-closed）。"""

    def __init__(self, name: str, desc: str, argv: list[str] | None, cwd: str,
                 env: dict | None = None, blocked: str = "") -> None:
        self.name, self.desc, self.argv, self.cwd = name, desc, argv, cwd
        self.env, self.blocked = env, blocked


def _split_cell(cell: str) -> list[str]:
    return [x for x in cell.split("|") if x]


class MapRow:
    """`verification.map.tsv` 的一行（列顺序 = 表头，见该文件顶部注释）。"""

    # 注意：元组顺序按 ruff RUF023 的字母序（属性名与列序无关，`__init__` 按名字赋值）。
    __slots__ = ("focused", "gotchas", "how_to_get_to_it", "lanes", "layer",
                 "neg_tier", "sub_features", "surface")

    def __init__(self, cells: list[str]) -> None:
        (self.surface, self.layer, self.sub_features, self.how_to_get_to_it,
         lanes, focused, tier, self.gotchas) = cells
        self.lanes, self.focused, self.neg_tier = _split_cell(lanes), _split_cell(focused), int(tier)

    @property
    def patterns(self) -> list[str]:
        return _split_cell(self.surface)


def parse_map(path: str | None = None) -> list[MapRow]:
    """读验证映射表。`#` 注释行与表头行跳过；用通用换行 ⇒ CRLF / LF 都吃（本文件是 CRLF）。"""
    p = path or os.path.join(REPO_ROOT, MAP_PATH)
    # 报错要指到**实际读的那个文件**：硬写 `MAP_PATH` 在解析临时文件时会把标签指向仓库那份 map，
    # 让人以为是仓库表坏了（2026-09-22 自己踩过：pytest 临时文件报出 docs/agents/verification.map.tsv）。
    label = MAP_PATH if os.path.abspath(p) == os.path.abspath(os.path.join(REPO_ROOT, MAP_PATH)) else p
    rows: list[MapRow] = []
    with open(p, encoding="utf-8") as fh:
        for lineno, raw in enumerate(fh, 1):
            line = raw.rstrip("\r\n")
            if not line.strip() or line.lstrip().startswith("#"):
                continue
            cells = line.split("\t")
            if tuple(cells) == COLUMNS:      # 表头
                continue
            if len(cells) != len(COLUMNS):
                raise ValueError(f"{label}:{lineno} 列数 {len(cells)} != {len(COLUMNS)}")
            row = MapRow(cells)
            stray = [x for x in row.lanes if x not in LANE_VOCAB]
            if stray:
                raise ValueError(
                    f"{label}:{lineno} 车道 id 不在词表内：{stray}"
                    "（词表见 docs/agents/verification.md §2；写错一个 id 就等于少跑一条车道）")
            # `UNCONDITIONAL_LANES` 在这里**真的被用上**（2026-09-22 审查指出它原先是死常量）：
            # 缺无条件车道 ⇒ **解析期**就报错，而不是等 `--affected` 在那个面上把它们**静默跳过**
            # （静默少跑一条 = 放松）。守卫里另有一份独立副本，那是刻意的交叉对账、不是重复。
            missing = [x for x in UNCONDITIONAL_LANES if x not in row.lanes]
            if missing:
                raise ValueError(
                    f"{label}:{lineno} 缺无条件车道：{missing}"
                    "（verification.md §1 决策表第 1 行「任何文件」都要跑这两条）")
            rows.append(row)
    if not rows:
        raise ValueError(f"{label} 没有数据行")
    return rows


def map_matches(pattern: str, path: str) -> bool:
    """只允许**路径前缀**（以 `/` 结尾）与**精确路径**两种形态；不做通配、不做 catch-all。

    ⚠ 必须与 `tests/test_verification_map.py::_matches` **逐字等价**——那份独立实现是对账的另一半，
    两边不等价时"两条路径对每个文件逐项相同"的结论就没有意义（2026-09-22 审查发现少了下面
    `rstrip("/")` 那一支）。目录形态对两侧尾斜杠的容忍在真实输入上是惰性的：`git ls-files` 从不
    产出以 `/` 结尾的路径；留着是因为守卫那份有，而等价是硬要求。
    """
    if pattern.endswith("/"):
        return path.startswith(pattern) or path.rstrip("/") == pattern.rstrip("/")
    return path == pattern


def affected_summary(rows: list[MapRow], files: list[str]) -> dict:
    """由改动面算「受影响集合」。未命中任何行的路径进 `unmapped`（调用方须 fail-closed）。"""
    lanes: set[str] = set()
    focused: set[str] = set()
    layers: list[str] = []
    unproven: set[str] = set()
    unmapped: list[str] = []
    for path in files:
        hit = [r for r in rows if any(map_matches(p, path) for p in r.patterns)]
        if not hit:
            unmapped.append(path)
            continue
        for r in hit:
            lanes.update(r.lanes)
            focused.update(r.focused)
            if r.layer not in layers:
                layers.append(r.layer)
            if r.neg_tier < 4:      # blast-radius 阶梯：到不了「跑了真代码」一律 unproven
                unproven.add(r.layer)
    return {"lanes": sorted(lanes), "focused": sorted(focused), "layers": layers,
            "unmapped": sorted(unmapped), "unproven": sorted(unproven)}


def _as_range(rev: str) -> str:
    """`<rev>` 或已经是范围 `A..B` ⇒ 一律归一成范围。

    **只有这一处**能把 rev 变成范围：改动面报告、车道①（`git diff --check`）、`changed_files` 三边
    必须同口径，否则会出现"受影响集合用 A、空白检查用 B"的分裂（这正是 `--affected` 最容易走偏的地方）。
    """
    return rev if ".." in rev else f"{rev}..HEAD"


def changed_files(rev: str) -> list[str] | None:
    """`<rev>..HEAD` 的改动文件；`rev` 也可以直接写成范围（`A..B`）——为了能在**真实历史**上
    评估某个单类改动集（三态红证用），不必克隆仓库。"""
    rng = _as_range(rev)
    proc = git("diff", "--name-only", rng)
    if proc.returncode != 0:
        return None
    return [ln.strip().replace("\\", "/") for ln in proc.stdout.split("\n") if ln.strip()]


#: focused 单元格里的路径一律**相对仓库根**（守卫据此对盘校验），但 runner 的 cwd 未必是仓库根。
#: ⇒ 「谁跑它」必须**显式**决定。把仓库相对路径"顺手"交给 cwd 不是仓库根的 runner 会拿到**假红**，
#: 本文件为此留了两条血证（2026-09-22，issue #292 的三态红证 B-web-src）：
#:
#:   血证 1（坐标系混用）：把 map 里的 `web/src` 原样交给 cwd=`web/` 的 vitest ⇒
#:     `No test files found, exiting with code 1` ⇒ 车道 FAIL / 整体 rc=1。
#:     而那一笔改动只碰了 `web/src/components/StepDetail.test.tsx` 一类前端文件，
#:     **红与改动无关**，是纯粹的假红。
#:   血证 2（潮水线以下的红）：修好过滤器之后实测，**同一类干净树跑两次结果不同**——一次 67 文件
#:     1067 例里 1 例超时（`web/src/components/StepDetail.window.test.tsx`，6224ms，即 map 的
#:     `frontend-src` 行 gotchas 里登记的 B-29 已知 flake），一次 **67 文件 1067 例全绿**（20.0s）。
#:     ⚠ 所以这里的红是**非确定性**的（不是"恒红"）——2026-09-22 首版把它写成了恒常事实，已更正。
#:     ⇒ 结论反而**更强**：同一棵树既红又绿 ⇒ 前端 vitest 的红**结构上无法归因**到本次改动。
#:
#: 取舍（与 Gate-0 自身的划分一致：快车道跑 / 重车道列出）：
#:   · **只内联 pytest 子集**——`pytest-full` 是重车道，而**子集**才是"失败后的增量重跑"真正便宜的面。
#:   · 前端 / 浏览器类 focused（vitest / e2e / live）**一律不内联**，只列进"需按 docs/agents/verification.md
#:     §2 命令人工跑"的清单，并附上"只看失败集合差集"的提醒。
#:   · 加新面时若想让某个 focused 内联，必须同时改 `focused_runner` 的判据与
#:     `tests/test_verification_map.py::test_focused_only_inlines_pytest_subsets` 的登记表——
#:     那是一道"要求你明确表态"的锁，不是可以绕过的装饰。
INLINE_RUNNER_PREFIXES = ("tests/",)


def focused_runner(path: str) -> str | None:
    """focused 路径由谁**内联**跑；`None` = 不内联（重车道 / 已知 flake ⇒ 人工跑）。

    **判据只看路径形态**，不做"就近挑一个 runner"：给 `web/**` 挑 vitest 正是上面两条血证的形状。
    """
    if path.startswith(INLINE_RUNNER_PREFIXES) or path.endswith(".py"):
        return "pytest"
    return None


def focused_manual_reason(path: str) -> str:
    """为什么这条 focused **不内联**。写进 `--affected` 的输出，免得被读成"map 漏配了"。

    三条都不是"忘了接"：`tests` 是整个套件（= 重车道 `pytest-full` 本身，子集才便宜）；
    `web/**` 两类重车道另有血证（见 `focused_runner`）；其余形态一律不猜 runner。
    """
    if path.rstrip("/") == "tests":
        return "整个测试目录 = 重车道 pytest-full 本身，按 §2 命令跑"
    if path.startswith("web/"):
        return "前端/浏览器重车道，按 §2 命令跑；vitest 在同类干净树上的读数非确定（有红有绿）⇒ 只看失败集合差集"
    return "非 pytest focused，没有可信的内联 runner，按 §2 命令人工跑"


def focused_lanes(focused: list[str]) -> tuple[list[Lane], list[str]]:
    """把 focused 路径变成可执行车道；返回 `(内联车道, 需人工跑的 focused)`。

    工具缺失一律 `argv=None`（fail-closed）。`None` 只来自 `focused_runner`，即"按设计不内联"，
    与"工具缺失"是两回事——后者会以 FAIL 现身，前者只会列进清单。
    """
    out: list[Lane] = []
    manual: list[str] = []
    py = venv_python()
    for target in focused:
        if focused_runner(target) != "pytest":
            manual.append(f"{target}（{focused_manual_reason(target)}）")
            continue
        out.append(Lane(
            f"focused-pytest:{target}", f"pytest {target}（受影响 focused 用例）",
            [py, "-m", "pytest", target, "-q", "-p", "no:randomly", "-p", "no:cacheprovider"]
            if py else None,
            REPO_ROOT, env=dict(os.environ, PYTHONUTF8="1", PYTHONPATH=""),
            blocked="找不到 .venv 解释器"))
    return out, manual


def build_lanes(since: str) -> list[Lane]:
    lanes: list[Lane] = []

    # ① 空白 / 冲突标记：AGENTS.md §14.10 的固定项。给了 --since 就查提交范围，
    #    否则查工作树（未提交改动）。`since` 允许就是范围形态（`A..B`）。
    rng = _as_range(since)
    diff_args = ["diff", "--check"] + ([rng] if since else [])
    lanes.append(Lane("diff-check", f"git diff --check {' '.join(diff_args[2:])}".strip(),
                      ["git", *diff_args], REPO_ROOT))

    # ② 后端静态检查：仓库既有的门禁命令就是 `ruff check .`（协议 §7 第 6 条）。
    ruff = venv_exe("ruff")
    lanes.append(Lane("ruff", "ruff check .", [ruff, "check", "."] if ruff else None,
                      REPO_ROOT, blocked="找不到 ruff（先 `uv sync` / 装依赖）"))

    # ③④ 前端静态检查：直接调包的 .js 入口，不经过 `npm`/`npx`/`.bin/*.cmd`——
    #     本机沙箱把 `cmd.exe` 拉黑（`.cmd` 秒退且报错字节是 GBK 的"拒绝访问。"），
    #     而 `.bin/oxlint` 是 POSIX sh 脚本、会用到 `dirname`/`sed`（shim 的 **PATH 里没有**
    #     coreutils——不是不存在，它们在 Git 自带目录里，见审计 §5.2 的更正块）。
    node = shutil.which("node")
    oxlint_js = os.path.join("node_modules", "oxlint", "bin", "oxlint")
    tsc_js = os.path.join("node_modules", "typescript", "bin", "tsc")
    have_js = os.path.isdir(os.path.join(WEB_DIR, "node_modules"))
    blocker = "" if have_js else "找不到 web/node_modules（先 `cd web && pnpm install`）"
    lanes.append(Lane("oxlint", "oxlint（web/）",
                      [node, oxlint_js] if (node and have_js) else None, WEB_DIR,
                      blocked=blocker or "找不到 node"))
    lanes.append(Lane("tsc", "tsc -b（web/，类型检查；不含 vite build）",
                      [node, tsc_js, "-b"] if (node and have_js) else None, WEB_DIR,
                      blocked=blocker or "找不到 node"))

    # ⑥b 前端样式 lint（#1364）：CSS 里的颜色字面量是本仓设计 token 失控的工程根因
    #     （Lane E 实测 149 种颜色字面量、60% 绕过 token）。规则与放行面全在
    #     `web/stylelint.config.mjs`（唯一真值），这里只负责把那条配置接进机械门禁。
    #     **不经过 `npx` / `.bin/*`**：同 ③④ 的理由（本机沙箱把 `.cmd` 拉黑）。
    stylelint_js = os.path.join("node_modules", "stylelint", "bin", "stylelint.mjs")
    have_stylelint = os.path.isfile(os.path.join(WEB_DIR, stylelint_js))
    lanes.append(Lane(
        "stylelint", "stylelint（web/src 的 CSS：禁颜色字面量）",
        [node, stylelint_js, "--config", "stylelint.config.mjs", "src/**/*.css"]
        if (node and have_stylelint) else None,
        WEB_DIR,
        blocked=("找不到 web/node_modules/stylelint（先 `cd web && pnpm install`）"
                 if not have_stylelint else "找不到 node"),
    ))

    # ⑤ 机械守卫（生成物同步 / 验证映射 / 索引可执行位 / 收据锚点 / e2e 选测 / CI 3.14 验证）：
    #    六类都是**跨面**不变量，各自在别处没有第二条能抓（跨 `src`↔`web` 的漂移、map 的腐烂、
    #    Unix-only 的 `EXE001`、常量与锚点不同步传播、workflow 漂移）⇒ **与改动面无关**、恒定跑。
    #    清单与理由见 `GUARD_TESTS`。
    py = venv_python()
    guard_env = dict(os.environ, PYTHONUTF8="1", PYTHONPATH="")
    lanes.append(Lane(
        "guards", "pytest 机械守卫：生成物同步 + 验证映射 + 索引可执行位 + 收据锚点 + e2e 选测 + CI 3.14（7 文件）",
        [py, "-m", "pytest", *GUARD_TESTS, "-q", "-p", "no:randomly", "-p", "no:cacheprovider"]
        if py else None,
        REPO_ROOT, env=guard_env,
        blocked="找不到 .venv 解释器",
    ))

    # ⑥ 覆盖闸门：唯一机械闸门。python 版是本机唯一跑得动的那版（`.sh` 依赖 coreutils）。
    lanes.append(Lane("coverage", "覆盖闸门 check_review_coverage.py",
                      [py, os.path.join("scripts", "check_review_coverage.py")] if py else None,
                      REPO_ROOT, blocked="找不到 .venv 解释器"))
    return lanes


# --------------------------------------------------------------------------- #
# receipt-present 收据在场检查（issue #1338 改动 3）
# --------------------------------------------------------------------------- #
#: 「docs-only」的**权威**判据在 `scripts/check_review_coverage.py::DOC_PATTERN`，能 import 到就
#: 直接引用它。import 不到时（例如测试用 importlib 按文件加载本模块，`sys.path` 里没有
#: `scripts/`）回落到下面的字面副本——此时跑的是**第二套口径**，改 `DOC_PATTERN` 必须同步
#: 改这里（两套口径必然漂移，靠人工同步；本节不另立测试）。
#: 与 scripts/check_review_coverage.py 的 DOC_PATTERN 保持同步（它是权威）。
_DOC_PATTERN_FALLBACK = (
    r'^(docs/.*\.(md|txt|rst|tsv|json|jsonl|ya?ml)$'
    r'|AGENTS\.md|CLAUDE\.md|CONTEXT\.md|[^/]*\.md)$'
)
#: 收据文件名：`docs/gate/<被测树 40 位 sha>.json`（入库文件名 = 引用口径）。
_RECEIPT_RE = re.compile(r"^docs/gate/([0-9a-f]{40})\.json$")
_LEDGER_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_COVERAGE_BASE_RE = re.compile(r"^覆盖区间:\s*([0-9a-f]{7,40})\.\.HEAD\s*$", re.MULTILINE)
_COVERAGE_COUNTS_RE = re.compile(
    r"^提交总数\s+(\d+)\s*/\s*已审查\s+(\d+)\s*/\s*待判定\s+(\d+)\s*$",
    re.MULTILINE,
)


@functools.cache
def _doc_pattern():
    try:
        from check_review_coverage import DOC_PATTERN as _p
    except ImportError:
        _p = _DOC_PATTERN_FALLBACK
    return re.compile(_p)


def _git_at(repo_root, *args: str) -> subprocess.CompletedProcess:
    """`git -C <repo_root>`：本节的 git 调用一律显式绑仓库根（复用上面的 `git()` 助手）。

    `-C <repo_root>` 已决定 git 的工作目录，`git()` 里 `cwd=REPO_ROOT` 在此冗余但无害；
    `repo_root` 缺省即 `REPO_ROOT` 时与旧实现逐字节等价。
    """
    return git("-C", str(repo_root), *args)


def _git_at_bytes(repo_root, *args: str,
                  input_bytes: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
    """Binary Git probe for tree paths/blob contents used by ledger fingerprinting."""
    return subprocess.run(
        ["git", "-C", str(repo_root), *args], input=input_bytes,
        capture_output=True, check=False,
    )


def _cat_file_batch(repo_root, objects: list[bytes]) -> dict[bytes, tuple[bytes, bytes, bytes] | None]:
    """Read many Git objects with one process; missing objects map to None."""
    requests = list(dict.fromkeys(objects))
    if not requests:
        return {}
    proc = _git_at_bytes(
        repo_root, "cat-file", "--batch",
        input_bytes=b"".join(obj + b"\n" for obj in requests),
    )
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", errors="replace").strip()
        raise ValueError(f"git cat-file --batch failed: {detail[:200]}")

    result: dict[bytes, tuple[bytes, bytes, bytes] | None] = {}
    cursor = 0
    for requested in requests:
        header_end = proc.stdout.find(b"\n", cursor)
        if header_end < 0:
            raise ValueError("truncated git cat-file batch header")
        fields = proc.stdout[cursor:header_end].split()
        if len(fields) == 2 and fields[1] == b"missing":
            result[requested] = None
            cursor = header_end + 1
            continue
        if len(fields) != 3:
            raise ValueError("malformed git cat-file batch header")
        if re.fullmatch(rb"[0-9a-f]{40}", requested) and fields[0] != requested:
            raise ValueError("git cat-file returned an unexpected object id")
        try:
            size = int(fields[2])
        except ValueError as exc:
            raise ValueError("invalid git cat-file batch object size") from exc
        content_start = header_end + 1
        content_end = content_start + size
        if content_end >= len(proc.stdout) or proc.stdout[content_end:content_end + 1] != b"\n":
            raise ValueError("truncated git cat-file batch object")
        result[requested] = (fields[0], fields[1], proc.stdout[content_start:content_end])
        cursor = content_end + 1
    if cursor != len(proc.stdout):
        raise ValueError("unexpected trailing data from git cat-file batch")
    return result


def _cat_file_path_batch(
    repo_root, paths: list[bytes],
) -> dict[bytes, tuple[bytes, bytes, bytes] | None]:
    """Resolve many commit paths, then fetch each distinct blob only once."""
    requests = list(dict.fromkeys(paths))
    if not requests:
        return {}
    proc = _git_at_bytes(
        repo_root, "cat-file", "--batch-check",
        input_bytes=b"".join(path + b"\n" for path in requests),
    )
    if proc.returncode != 0:
        detail = proc.stderr.decode("utf-8", errors="replace").strip()
        raise ValueError(f"git cat-file --batch-check failed: {detail[:200]}")
    lines = proc.stdout.splitlines()
    if len(lines) != len(requests):
        raise ValueError("truncated git cat-file batch-check output")
    blob_ids: dict[bytes, bytes] = {}
    result: dict[bytes, tuple[bytes, bytes, bytes] | None] = {}
    for path, line in zip(requests, lines, strict=True):
        fields = line.split()
        if len(fields) == 2 and fields[1] == b"missing":
            result[path] = None
        elif (len(fields) == 3 and re.fullmatch(rb"[0-9a-f]{40}", fields[0])
              and fields[1] == b"blob"):
            blob_ids[path] = fields[0]
        else:
            result[path] = None
    contents = _cat_file_batch(repo_root, list(dict.fromkeys(blob_ids.values())))
    result.update({path: contents.get(blob_id) for path, blob_id in blob_ids.items()})
    return result


def _gate0_lanes_from_source(source: bytes) -> tuple[str, ...] | None:
    """Read a literal historical Gate-0 lane declaration without executing it."""
    try:
        module = ast.parse(source.decode("utf-8"))
    except (UnicodeDecodeError, SyntaxError):
        return None
    bindings = []
    for node in ast.walk(module):
        if (isinstance(node, ast.Name) and node.id == "GATE0_LANE_IDS"
                and not isinstance(node.ctx, ast.Load)):
            bindings.append(node)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            if node.name == "GATE0_LANE_IDS":
                bindings.append(node)
        elif isinstance(node, ast.ExceptHandler) and node.name == "GATE0_LANE_IDS":
            bindings.append(node)
        elif isinstance(node, (ast.MatchAs, ast.MatchStar)):
            if node.name == "GATE0_LANE_IDS":
                bindings.append(node)
        elif isinstance(node, ast.MatchMapping) and node.rest == "GATE0_LANE_IDS":
            bindings.append(node)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                bound_name = alias.asname or (
                    alias.name.partition(".")[0] if isinstance(node, ast.Import)
                    else alias.name
                )
                if bound_name == "GATE0_LANE_IDS" or alias.name == "*":
                    bindings.append(alias)
    if len(bindings) != 1 or not isinstance(bindings[0], ast.Name):
        return None
    assignments = []
    for node in module.body:
        if isinstance(node, ast.Assign):
            targets = node.targets
            value = node.value
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
            value = node.value
        else:
            continue
        if any(isinstance(target, ast.Name) and target.id == "GATE0_LANE_IDS"
               for target in targets):
            if len(targets) != 1 or value is None:
                return None
            assignments.append(value)
    if len(assignments) != 1:
        return None
    try:
        lane_ids = ast.literal_eval(assignments[0])
    except (ValueError, TypeError):
        return None
    if (
        not isinstance(lane_ids, (tuple, list))
        or not lane_ids
        or any(not isinstance(name, str) or not name.strip() for name in lane_ids)
        or len(set(lane_ids)) != len(lane_ids)
    ):
        return None
    return tuple(lane_ids)


def _git_tree_entries(content: bytes) -> list[tuple[bytes, bytes, bytes]]:
    """Decode Git's binary tree format into (mode, name, object id) entries."""
    entries = []
    cursor = 0
    while cursor < len(content):
        mode_end = content.find(b" ", cursor)
        name_end = content.find(b"\0", mode_end + 1) if mode_end >= 0 else -1
        oid_start = name_end + 1
        oid_end = oid_start + 20  # this repository uses SHA-1 object ids
        if mode_end < 0 or name_end < 0 or oid_end > len(content):
            raise ValueError("malformed Git tree object")
        entries.append((content[cursor:mode_end], content[mode_end + 1:name_end],
                        content[oid_start:oid_end]))
        cursor = oid_end
    return entries


def _review_ledger_digest(contents: list[tuple[bytes, bytes]]) -> str:
    digest = hashlib.sha256(b"intelligence-agent/review-ledger/v1\0")
    for path, content in sorted(contents):
        normalized = content.replace(b"\r\n", b"\n")
        digest.update(len(path).to_bytes(8, "big"))
        digest.update(path)
        digest.update(len(normalized).to_bytes(8, "big"))
        digest.update(normalized)
    return digest.hexdigest()


def _review_ledger_sha256_many(repo_root, root_trees: dict[str, bytes]) -> dict[str, str]:
    """Fingerprint many historical trees with batched tree/blob reads."""
    root_docs: dict[str, bytes | None] = {}
    docs_requests: set[bytes] = set()
    for root_oid, content in root_trees.items():
        docs_oid = next((oid.hex().encode("ascii") for mode, name, oid in _git_tree_entries(content)
                         if name == b"docs" and mode == b"40000"), None)
        root_docs[root_oid] = docs_oid
        if docs_oid is not None:
            docs_requests.add(docs_oid)

    docs_objects = _cat_file_batch(repo_root, sorted(docs_requests))
    root_files: dict[str, list[tuple[bytes, bytes]]] = {oid: [] for oid in root_trees}
    docs_shards: dict[bytes, bytes | None] = {}
    for root_oid, docs_oid in root_docs.items():
        if docs_oid is None:
            continue
        obj = docs_objects.get(docs_oid)
        if obj is None or obj[1] != b"tree":
            raise ValueError("cannot read docs tree for review ledger")
        docs_entries = _git_tree_entries(obj[2])
        shard_oid = None
        for mode, name, oid in docs_entries:
            if name == b"review_ledger.tsv":
                if mode not in {b"100644", b"100755"}:
                    raise ValueError("review_ledger.tsv must be a regular file")
                root_files[root_oid].append((b"docs/review_ledger.tsv", oid.hex().encode("ascii")))
            elif name == b"review_ledger.d":
                if mode != b"40000":
                    raise ValueError("review_ledger.d must be a directory")
                shard_oid = oid.hex().encode("ascii")
        docs_shards[docs_oid] = shard_oid

    pending: dict[bytes, list[tuple[str, bytes]]] = {}
    for root_oid, docs_oid in root_docs.items():
        shard_oid = docs_shards.get(docs_oid) if docs_oid is not None else None
        if shard_oid is not None:
            pending.setdefault(shard_oid, []).append((root_oid, b"docs/review_ledger.d/"))
    while pending:
        objects = _cat_file_batch(repo_root, sorted(pending))
        next_pending: dict[bytes, list[tuple[str, bytes]]] = {}
        for tree_oid, contexts in pending.items():
            obj = objects.get(tree_oid)
            if obj is None or obj[1] != b"tree":
                raise ValueError("cannot read review-ledger shard tree")
            for mode, name, oid in _git_tree_entries(obj[2]):
                if mode == b"40000":
                    child_oid = oid.hex().encode("ascii")
                    for root_oid, prefix in contexts:
                        next_pending.setdefault(child_oid, []).append(
                            (root_oid, prefix + name + b"/"),
                        )
                elif mode in {b"100644", b"100755"} and name.endswith(b".tsv"):
                    blob_oid = oid.hex().encode("ascii")
                    for root_oid, prefix in contexts:
                        root_files[root_oid].append((prefix + name, blob_oid))
                elif mode not in {b"100644", b"100755"}:
                    raise ValueError("review-ledger entries must be regular files or directories")
        pending = next_pending

    blob_requests = sorted({blob_oid for files in root_files.values()
                            for _path, blob_oid in files})
    blob_objects = _cat_file_batch(repo_root, blob_requests)
    digests = {}
    for root_oid, files in root_files.items():
        contents = []
        for path, blob_oid in files:
            obj = blob_objects.get(blob_oid)
            if obj is None or obj[1] != b"blob":
                raise ValueError("cannot read review-ledger blob")
            contents.append((path, obj[2]))
        digests[root_oid] = _review_ledger_digest(contents)
    return digests


def review_ledger_sha256(repo_root, revision: str) -> str:
    """Hash every tracked review-ledger TSV in a Git tree, independent of the worktree.

    Paths are sorted and length-framed with their contents; CRLF is normalized to LF.
    This includes every row and description in the legacy file and sharded ledger.
    `git cat-file --batch` keeps large sharded ledgers to one content subprocess.
    """
    listed = _git_at_bytes(
        repo_root, "ls-tree", "-r", "-z", "--full-tree", revision,
        "--", "docs/review_ledger.tsv", "docs/review_ledger.d",
    )
    if listed.returncode != 0:
        detail = listed.stderr.decode("utf-8", errors="replace").strip()
        raise ValueError(f"cannot list review ledger at {revision}: {detail[:200]}")

    ledger_blobs: list[tuple[bytes, bytes]] = []
    for record in listed.stdout.split(b"\0"):
        if not record:
            continue
        try:
            metadata, path = record.split(b"\t", 1)
            mode, kind, oid = metadata.split(b" ", 2)
        except ValueError as exc:
            raise ValueError("malformed git ls-tree response for review ledger") from exc
        if path == b"docs/review_ledger.d" and (mode != b"040000" or kind != b"tree"):
            raise ValueError("review_ledger.d must be a directory")
        is_ledger_file = (
            path == b"docs/review_ledger.tsv"
            or (path.startswith(b"docs/review_ledger.d/") and path.endswith(b".tsv"))
        )
        if is_ledger_file and (mode not in {b"100644", b"100755"} or kind != b"blob"):
            raise ValueError(f"review-ledger entry must be a regular file: {path!r}")
        if kind != b"blob":
            continue
        if not (
            path == b"docs/review_ledger.tsv"
            or (path.startswith(b"docs/review_ledger.d/") and path.endswith(b".tsv"))
        ):
            continue
        ledger_blobs.append((path, oid))

    objects = _cat_file_batch(repo_root, [oid for _path, oid in ledger_blobs])
    contents = []
    for path, oid in ledger_blobs:
        obj = objects.get(oid)
        if obj is None or obj[1] != b"blob":
            raise ValueError("cannot read review ledger blob")
        contents.append((path, obj[2]))
    return _review_ledger_digest(contents)


def _review_ledger_coverage(repo_root, results: list[tuple[Lane, int, float, str]]) -> dict | None:
    """Capture the coverage lane's immutable base and row counts."""
    lanes = [(rc, output) for lane, rc, _seconds, output in results if lane.name == "coverage"]
    if len(lanes) != 1:
        return None
    _rc, output = lanes[0]
    base_match = _COVERAGE_BASE_RE.search(output)
    counts_match = _COVERAGE_COUNTS_RE.search(output)
    if base_match is None or counts_match is None:
        return None
    base_proc = _git_at(repo_root, "rev-parse", "--verify", f"{base_match.group(1)}^{{commit}}")
    base = base_proc.stdout.strip().lower()
    if base_proc.returncode != 0 or not re.fullmatch(r"[0-9a-f]{40}", base):
        return None
    total, covered, pending = (int(value) for value in counts_match.groups())
    if total != covered + pending:
        return None
    return {"base": base, "total": total, "covered": covered}


def _review_ledger_receipt(repo_root, tested_sha: str,
                           results: list[tuple[Lane, int, float, str]]) -> dict:
    """The ledger and coverage evidence attached to one measured Git tree."""
    return {
        "sha256": review_ledger_sha256(repo_root, tested_sha),
        "coverage": _review_ledger_coverage(repo_root, results),
    }


#: receipt-present 检查的采用窗锚点。钉死为常量：豁免边界不随 "receipt-present" 字面量的
#: 增删漂移（动态 `git log -S` 探测会在字面量被删改后静默后移）。
#:
#: 2026-10-25 用户裁决第二次锚定：首锚 1a28072df749（#1338 改动 3）的 7 天 warn-only 窗在
#: 2026-10-25T09:21:24Z 到期转硬后，实测出现**收据出生死锁**——strict up-to-date 迫使在途
#: PR 落 sync merge，而 `commit_file_changes` 对 merge 提交按第一父取 diff（含 main 带入的
#: 代码）⇒ 形状④尾判被破坏；且「冻结 tip 裸跑全量」自身会被 receipt-present 判红（6/7），
#: 落下的是无效 FAIL 收据 ⇒ 硬口径下第一张 PASS 收据无法出生（实测复现：PR #1596 gate0
#: run 40181451067，6 违规；#1595 run 40179483969 于 09:10 warn-only 放行）。锚点前移 =
#: 重开一轮采用窗：锚点之前的提交（含全部在途 PR）机械豁免，锚点日期起重新计 7 天宽限。
#:
#: 2026-11-01 第三次锚定（#1662，用户裁决 A）：69befba3da74 生于 2026-10-25T17:11:06+08:00，
#: 7 天窗右端 2026-11-01T09:11Z 已过；#1486 第八棒 tip d97b00f26 于 12:13Z 裸跑 gate0 得 6/7
#: ——guards 车道的 receipt-present 判红 18 笔代码提交（本分支此前没撞上过期：自 merge-base
#: a49a2b9c5 起 main 上新增的 12 张收据都在旧窗内；这是第一支在到期后撞上死锁的分支）。锚点
#: 取 d97b00f26：它是本笔的第一父（第八棒冻结 tip）、也是新 tip 的祖先，锚到它使 merge-base
#: a49a2b9c5 起的全部 19 笔机械豁免；三选一实测（同一脚本直接调
#: `receipt_present_check(bootstrap_sha=…)`）：锚 69befba3d ⇒ 18 违规 / 转硬，锚
#: a49a2b9c5（merge-base）⇒ 仍 18 违规 / 仅靠 warn-only（窗到 2026-11-03T16:52Z，两天后同样
#: 转硬，等于把死锁推迟而非解除），锚 d97b00f26 ⇒ 0 违规。宽限窗从锚点提交时间
#: 2026-11-01T12:00:04Z 起算 7 天，右端 2026-11-08T12:00:04Z。**不**锚到 origin/main
#: 2b04fa767：它不是本分支 HEAD 的祖先，与 scope 内提交无祖先关系会被
#: `merge-base --is-ancestor` 判成「早于锚点」而把全部提交机械豁免——
#: 那是把判据挖空，不是重开采用窗；锚点日期也不得伪造。
#:
#: ⚠ **全局影响（AC5）**：d97b00f26 是**分支私有**提交（`merge-base --is-ancestor d97b00f26
#: origin/main` = rc 1），且本常量只随「设锚的那一笔」（738e67333，第一父就是 d97b00f26）
#: 传播——实测 801 个 ref 里 `scripts/gate0.py` 命中本 tip 版 blob 的只有本分支 1 条，而
#: 「有常量、缺锚点」这种 fail-open 形状在仓里 **0 例**，合并（而非 cherry-pick / rebase 局部
#: 摘取）必然把两者一起带来。⇒ **#1486 合并进 main 之前**，其他分支/PR 跑的是**各自树里的旧
#: 常量**（实测 origin/main、codex/issue-1530、codex/session-delete-projection、claude/1499
#: 均为 69befba3da74），本笔对他们**没有任何影响**；**合并之后**，从 main 切出的分支把 d97b00f26
#: 当祖先 ⇒ 不会被 fail-open 挖空；7 天窗仍按 d97b00f26 计（2026-11-08T12:00:04Z），到期后的
#: 风险见 ① 与设计缺陷本体。真正的残余风险只有两条：① 合并前 fork 且**到 2026-11-08 之后仍未同步 main**
#: 的分支，会在自己的锚点上复现本次死锁（`69befba3d` 的窗已于 2026-11-01T09:11Z 到期，**这是
#: 重锚前就存在的状态**，不是本笔引入）；② 用 cherry-pick / rebase / 手工只摘 gate0.py 一处
#: hunk 的分支会拿到常量却拿不到祖先 ⇒ 该分支 receipt-present 归零（fail-open），直到补上
#: d97b00f26。以上取舍属**裁决 A（锚点前移重开采用窗）的必然代价**，不是本笔擅自扩大的口径。
#: 更正（#1662 R2 P3-B）：上一轮锚点 69befba3d **不是**当时的私有 tip —— 它是 main 第一父链上
#: 的 #1595 合并提交（`git rev-list --first-parent origin/main` 第 40 位），采纳它的 31bdb7345
#: 对它是 `merge-base --is-ancestor` rc 0，即被采纳时已是 main 祖先 ⇒ 上一轮**不存在**跨分支
#: fail-open 这一类风险；本轮因 merge-base a49a2b9c5 之后没有可用的近期 main 祖先，才**首次**
#: 引入「锚点不在共享历史里」这个取舍。② 也由
#: follow-up 票（新分支收据自举）一并处理，本常量不承担该修复。
#:
#: 交付结构（#1662 P3-2）：**每个裸全量跑过的 tip 各落一份 `docs/gate/<sha>.json`，其后的纯收据
#: 落盘提交再由下一份收据覆盖**——所以「最终 tip 自身没有同名收据文件」是形状④的正常形态
#: （`receipt_present_check` 对纯收据落盘提交本来就豁免），不是漏跑。
#:
#: **首张**收据自举（新分支出生第一张 PASS 收据）已由 #1663 覆盖：见 `receipt_present_check()`
#: 的「首张收据自举」分支。同形死锁的**第二代**（收据落地之后台账继续漂移、又累计无收据提交）
#: 由 #1692 覆盖：`receipt_present_check()` 的「第二代自举」分支——只放行含 stale-ledger 违规、
#: 且区间内落过的收据在 HEAD 树里全部仍在的现场。本常量只承担采用窗锚点，两者都不由它承担。
_RECEIPT_BOOTSTRAP_SHA = "d97b00f26a43e36fc289c16cf89dbd66e02dda8e"
# A receipt requires a ledger binding when its tested Gate-0 source contains this marker.
_LEDGER_BINDING_MARKER = "review-ledger-binding-v1"
# donor 身份判定的递归深度上限（侧转手链长度）。超限按「不成立」处理（fail-closed），
# 不让 `RecursionError` 裸穿 `receipt_present_check`（r10 Standards P4-1）。
_DONOR_MAX_DEPTH = 200


def receipt_bootstrap_sha(repo_root=None) -> str | None:
    """receipt-present 的采用窗锚点（钉死的常量，见 `_RECEIPT_BOOTSTRAP_SHA`）。

    Bootstrap 规则（#1338 改动 3）：锚点**之前**的提交、以及锚点自身都在检查范围外——
    这也是在途 PR（提交早于当前锚点）被豁免的机械形式。锚点日期同时决定 7 天 warn-only
    宽限窗的起点；历次锚定理由见常量处注释。
    """
    return _RECEIPT_BOOTSTRAP_SHA


def head_tree_receipts(repo_root=None) -> dict:
    """HEAD 树里 `docs/gate/<40hex>.json` 的校验结果：{sha: {"valid": bool, "reason": str}}。

    有效 iff：可解析 JSON、`sha` 字段 == 文件名、`tree` == `git rev-parse <sha>^{tree}`、
    `result` == "PASS"、**`passed`/`total` 为 int 且相等**（缺字段时两边都是 None，
    `None == None` 为真，必须显式拒绝——否则三字段手写收据能顶掉整条在场检查）。
    新收据还须带 `review_ledger`，其摘要按收据 `sha` 对应的 Git tree 重算。仅 rollout 提交之前
    的历史收据可缺字段；rollout 之后缺字段即 invalid。不从当前 HEAD 或工作树补造旧收据的指纹。
    任何带有 `source_object_verification` 字段的收据都仅作归档并判无效，即使源对象后来可读。
    其余一律 invalid（**当它不存在** = fail-closed）。`{}` 既可能是"树里确实没收据"，也可能是
    "读失败"——要分这两者请用 `_head_tree_receipts_scan()`（它给出扫描是否可信）。
    """
    return _head_tree_receipts_scan(repo_root)[0]


def _head_tree_receipts_scan(repo_root=None) -> tuple[dict, bool]:
    """`head_tree_receipts()` 的三态版本：`(收据表, 扫描是否可信)`。

    "读不到"必须与"确实为空"分开（#1663 P1-2）：收据清单或校验所需的 Git 对象读失败时返回
    `(…, False)`。若把前者当后者，下游「零收据 ⇒ 允许首张自举」的判据会在一次瞬时读失败下
    fail-open —— 删一张收据走不通，一次 `ls-tree` / 历史树台账抖动就够。
    """
    repo_root = repo_root or REPO_ROOT
    proc = _git_at_bytes(
        repo_root, "ls-tree", "-r", "-z", "--full-tree", "HEAD", "--", "docs/gate/",
    )
    receipts: dict = {}
    scan_ok = True
    if proc.returncode != 0:
        return {}, False
    receipt_blobs: dict[str, bytes] = {}
    for record in proc.stdout.split(b"\0"):
        if not record:
            continue
        try:
            metadata, path = record.split(b"\t", 1)
            _mode, kind, blob_oid = metadata.split(b" ", 2)
        except ValueError:
            return {}, False
        m = re.fullmatch(rb"docs/gate/([0-9a-f]{40})\.json", path)
        if m is None or kind != b"blob":
            continue
        sha = m.group(1).decode("ascii")
        receipt_blobs[sha] = blob_oid
    if not receipt_blobs:
        return {}, True

    tree_requests = {sha: sha.encode("ascii") + b"^{tree}" for sha in receipt_blobs}
    try:
        objects = _cat_file_batch(
            repo_root,
            list(receipt_blobs.values()) + list(tree_requests.values()),
        )
    except (OSError, ValueError) as exc:
        return {
            sha: {"valid": False, "reason": f"无法批量读取收据对象：{exc}"}
            for sha in receipt_blobs
        }, False
    parsed: dict[str, tuple[dict, str, bytes]] = {}
    lane_manifests: dict[str, frozenset[str]] = {}
    for sha, blob_oid in receipt_blobs.items():
        receipt_object = objects.get(blob_oid)
        if receipt_object is None or receipt_object[1] != b"blob":
            receipts[sha] = {"valid": False, "reason": "git show 失败"}
            scan_ok = False  # 批量读了却拿不到该对象 ⇒ 读不全，不是"这张收据无效"
            continue
        try:
            obj = json.loads(receipt_object[2].decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            receipts[sha] = {"valid": False, "reason": "不是合法 JSON"}
            continue
        if not isinstance(obj, dict):
            receipts[sha] = {"valid": False, "reason": "顶层不是 JSON 对象"}
            continue
        if obj.get("sha") != sha:
            receipts[sha] = {"valid": False,
                             "reason": f"sha 字段 {obj.get('sha')!r} 与文件名不符"}
            continue
        if "source_object_verification" in obj:
            receipts[sha] = {
                "valid": False,
                "reason": "source object is marked unverifiable historical",
            }
            continue
        tree_request = tree_requests[sha]
        tree_object = objects.get(tree_request)
        if tree_object is None or tree_object[1] != b"tree" or obj.get("tree") != tree_object[0].decode("ascii"):
            receipts[sha] = {"valid": False, "reason": "tree 字段与 git rev-parse 不符"}
            continue
        passed, total = obj.get("passed"), obj.get("total")
        if (
            obj.get("result") != "PASS"
            or not (type(passed) is int and type(total) is int and total > 0)
            or passed != total
        ):
            receipts[sha] = {"valid": False, "reason": "result/passed/total 不是全绿"}
            continue
        lanes = obj.get("lanes")
        if not isinstance(lanes, list) or len(lanes) != total:
            receipts[sha] = {"valid": False, "reason": "车道清单数量与 total 不符"}
            continue
        lane_names = [lane.get("name") for lane in lanes if isinstance(lane, dict)]
        if (
            len(lane_names) != total
            or any(not isinstance(name, str) or not name.strip() for name in lane_names)
            or len(set(lane_names)) != total
        ):
            receipts[sha] = {"valid": False, "reason": "车道清单名称缺失或重复"}
            continue
        if frozenset(lane_names) not in _GATE0_RECEIPT_LANE_MANIFESTS:
            receipts[sha] = {"valid": False, "reason": "车道清单名称不匹配已知 Gate-0 车道"}
            continue
        if any(
            lane.get("status") != "PASS"
            or type(lane.get("rc")) is not int
            or lane.get("rc") != 0
            for lane in lanes
        ):
            receipts[sha] = {"valid": False, "reason": "车道清单不是全绿"}
            continue
        parsed[sha] = (obj, tree_object[0].decode("ascii"), tree_object[2])
        lane_manifests[sha] = frozenset(lane_names)

    manifest_shas = list(lane_manifests)
    try:
        source_objects = _cat_file_path_batch(
            repo_root,
            [sha.encode("ascii") + b":scripts/gate0.py"
             for sha in manifest_shas],
        )
        source_error = ""
    except (OSError, ValueError) as exc:
        source_objects = {}
        source_error = f"：{exc}"
        scan_ok = False
    eligible: dict[str, tuple[dict, str, str | None]] = {}
    lane_definition_cache: dict[bytes, tuple[str, ...] | None] = {}
    for sha, (obj, tree, _content) in parsed.items():
        source = source_objects.get(sha.encode("ascii") + b":scripts/gate0.py")
        source_lanes = None
        if source is not None and source[1] == b"blob":
            if source[0] not in lane_definition_cache:
                lane_definition_cache[source[0]] = _gate0_lanes_from_source(source[2])
            source_lanes = lane_definition_cache[source[0]]
        if source_lanes is None or frozenset(source_lanes) != lane_manifests[sha]:
            receipts[sha] = {
                "valid": False,
                "reason": "车道清单与被测 Gate-0 定义不符" + source_error,
            }
            continue
        if "review_ledger" not in obj:
            # A missing source cannot prove this was a legacy Gate-0 tree; fail closed.
            if source is None or source[1] != b"blob" or _LEDGER_BINDING_MARKER.encode() in source[2]:
                receipts[sha] = {
                    "valid": False,
                    "reason": ("review_ledger 缺失（该收据位于 ledger-binding rollout 之后"
                               + source_error + "）"),
                }
                continue
            eligible[sha] = (obj, tree, None)
            continue

        binding = obj["review_ledger"]
        if not isinstance(binding, dict):
            receipts[sha] = {"valid": False, "reason": "review_ledger 不是对象"}
            continue
        recorded_digest = binding.get("sha256")
        if not isinstance(recorded_digest, str) or not _LEDGER_SHA256_RE.fullmatch(recorded_digest):
            receipts[sha] = {"valid": False, "reason": "review_ledger.sha256 格式无效"}
            continue
        coverage = binding.get("coverage")
        if not isinstance(coverage, dict):
            receipts[sha] = {"valid": False, "reason": "review_ledger.coverage 缺失或无效"}
            continue
        coverage_base = coverage.get("base")
        coverage_total = coverage.get("total")
        coverage_covered = coverage.get("covered")
        if (
            not isinstance(coverage_base, str)
            or not re.fullmatch(r"[0-9a-f]{40}", coverage_base)
            or not isinstance(coverage_total, int)
            or isinstance(coverage_total, bool)
            or not isinstance(coverage_covered, int)
            or isinstance(coverage_covered, bool)
            or coverage_total <= 0
            or coverage_covered < 0
            or coverage_covered > coverage_total
        ):
            receipts[sha] = {"valid": False, "reason": "review_ledger.coverage 摘要无效"}
            continue
        eligible[sha] = (obj, tree, recorded_digest)

    root_trees = {tree: content for _obj, tree, content in parsed.values()}
    try:
        ledger_fingerprints = _review_ledger_sha256_many(
            repo_root,
            {tree: root_trees[tree] for _obj, tree, _digest in eligible.values()},
        )
    except (OSError, ValueError) as exc:
        ledger_fingerprints = {}
        ledger_error = str(exc)
        scan_ok = False
    else:
        ledger_error = ""

    for sha, (obj, tree, recorded_digest) in eligible.items():
        measured_digest = ledger_fingerprints.get(tree)
        if measured_digest is None:
            reason = "无法读取被测树台账指纹：" + (ledger_error or "Git tree 不可读")
            if recorded_digest is None:
                reason = "无法为历史收据读取被测树台账指纹：" + (ledger_error or "Git tree 不可读")
            receipts[sha] = {"valid": False, "reason": reason}
            continue
        if recorded_digest is not None and recorded_digest != measured_digest:
            receipts[sha] = {
                "valid": False,
                "reason": "review_ledger.sha256 与被测树台账内容不符",
            }
            continue
        receipts[sha] = {
            "valid": True,
            "reason": "",
            "ledger_sha256": recorded_digest or measured_digest,
        }
    return receipts, scan_ok


def commit_file_changes(repo_root, c: str) -> list:
    """一笔提交的 (status, path) 列表；merge 提交对**第一父**取 diff。"""
    proc = _git_at(repo_root, "rev-list", "--parents", "-n", "1", c)
    fields = proc.stdout.split()
    if proc.returncode != 0 or not fields:
        return []
    parents = fields[1:]
    if len(parents) > 1:
        diff = _git_at(repo_root, "diff", "--name-status", parents[0], c)
    else:
        diff = _git_at(repo_root, "diff-tree", "--no-commit-id", "--name-status", "-r", c)
    changes = []
    for line in diff.stdout.split("\n"):
        parts = line.split("\t")
        if len(parts) >= 2 and parts[0].strip():
            status = parts[0].strip()
            if status.startswith("R") and len(parts) >= 3:
                # 改名（`R100\t旧\t新`）取**新**路径：判的是落点树里的位置，旧路径已不存在。
                path = parts[2].strip()
            else:
                path = parts[1].strip()
            changes.append((status, path))
    return changes


def is_pure_docs_commit(changes: list) -> bool:
    """纯 docs 提交：每笔改动都是 A/M 且路径全在 docs/**（SDD §8.1 口径）。

    D（删除）/ R（改名）等一律不得免检：删 docs 文件或把文件移出 docs/ 都可能改变构建
    输入，不能按"纯文档改动"放行（#1338 P2-3）。
    """
    return bool(changes) and all(
        s in ("A", "M") and _doc_pattern().match(p) for s, p in changes
    )


def is_pure_receipt_landing(changes: list) -> bool:
    """纯收据落盘提交（只**新增** docs/gate/<40hex>.json）⇒ 豁免。

    否则"收据入库产生新 head"会让新 head 又要求自己的收据——无限回归（#1338 改动 3）。
    """
    return bool(changes) and all(
        s == "A" and _RECEIPT_RE.match(p) for s, p in changes
    )


def _in_range_receipt_landings(repo_root, base: str, head: str) -> set[str]:
    """区间内**曾**落盘过的 `docs/gate/<sha>.json` 的 sha 集合（看新增，不看现存/有效）。

    #1663 P1-1：HEAD 树里「现存且有效」的收据可由分支自己制造（删掉 / 改坏即可清零），
    "本分支还没落过任何收据"不能这么判。这里看的是**落地历史**：一笔提交新增了
    `docs/gate/<sha>.json` ⇒ 该 sha 曾在本区间内落地。删除、改名、改成无效内容都不抹掉这条记录。

    回归到 base 之前的路径不算：只取 `base..head` 内新增的。两处 git 口径是必需的（#1663 R2
    P1-1 的两条漏检形态，缺一不可）：

    · `-m`：默认 `git log` **不对 merge 提交做 diff**（既不按第一父也不按第二父），于是"收据
      只在 merge 提交里首次出现"（冲突解决时把 `docs/gate/<sha>.json` 一起带进 merge）看不见。
      `-m` 让 merge 按**每个父**各出一份 diff；同一笔 merge 可能输出两次，`set` 天然去重。
      （`--diff-merges=first-parent` 是等价替代，两者语义二选一、不叠加。）
    · `--no-renames`：默认开改名检测，`docs/gate/staged.json → docs/gate/<sha>.json`（或从
      `docs/gate/archive/` 恢复）判成 `R100`，既不是 `A` 也不落在 `_RECEIPT_RE` 上 ⇒ 漏检。
      关掉改名检测后按"删 + 增"输出，新路径成为 `A`。

    另外只收 **`t ∈ base..head`** 的收据：`-m` 也会把"例行 sync merge 从 main 带进来的别人
    收据"按第一父输出成 `A`（相对本分支第一父确实是新增），但那些文件名指向的提交不在本区间内。
    不滤掉它们会把"本分支从未落过收据"永远判假 = 首张收据自举（gen-1）死锁复发。

    读出失败 ⇒ 抛 `OSError`，由调用方转成红（fail-closed），不返回"空集"冒充"没落过"。
    """
    proc = _git_at(repo_root, "log", "-m", "--no-renames", "--format=", "--name-only",
                   "--diff-filter=A", f"{base}..{head}", "--", GATE_DIR + "/")
    if proc.returncode != 0:
        raise OSError((proc.stderr or proc.stdout).strip()[:200] or "git log 失败")
    rev = _git_at(repo_root, "rev-list", f"{base}..{head}")
    if rev.returncode != 0:
        raise OSError((rev.stderr or rev.stdout).strip()[:200] or "git rev-list 失败")
    range_set = {x for x in rev.stdout.split("\n") if x.strip()}
    landed: set[str] = set()
    for line in proc.stdout.split("\n"):
        m = _RECEIPT_RE.match(line.strip())
        if m is not None and m.group(1) in range_set:
            landed.add(m.group(1))
    return landed


def transfer_diff_docs_only(repo_root, p: str, c: str) -> bool:
    """SDD §8.1 读数传递规则的机械形式：p（冻结树）之后只多了 docs/台账类改动 ⇒ c 可复用 p 的读数。

    传递的是**读数**，不是"看起来差不多"：只认 A/M 的 docs-only 路径，任何删除、改名或非 docs
    路径都会让传递失效。
    """
    proc = _git_at(repo_root, "diff", "--name-status", p, c)
    if proc.returncode != 0:
        return False
    rows = [ln.split("\t") for ln in proc.stdout.split("\n") if ln.strip()]
    return all(len(r) >= 2 and r[0] in ("A", "M") and _doc_pattern().match(r[1]) for r in rows)


def _receipt_main_published(repo_root, path: str) -> set[str]:
    """`origin/main` 第一父线上出版过的 blob 集合（路径项/内容项共用）。

    枚举以 `--first-parent --full-history` 为界：被 main merge 进来又丢弃的侧支提交不算出版；
    `--full-history` 防止默认路径简化把「main 真的出版过、后来被一笔 TREESAME merge 换掉」的
    提交剪掉——但当前 git 实测在 `--first-parent` 之下它不改变集合（见 `_receipt_path_was_touched`
    docstring 的 M30 = 0；保留它是跨 git 版本的 belt-and-braces 与 r9 语义连续性，**不是牙齿**）。
    读失败（`log` rc≠0 / 单笔 `rev-parse` 失败）⇒ 缺项；调用方按集合为空处理
    （fail-closed，绝不因为读不到就放行）。
    """
    candidates: set[str] = set()
    main_paths = _git_at(repo_root, "log", "--first-parent", "--full-history",
                         "--format=%H", "origin/main", "--", path)
    if main_paths.returncode == 0:
        for main_commit in main_paths.stdout.split():
            got = _git_at(repo_root, "rev-parse", f"{main_commit}:{path}")
            if got.returncode == 0:
                candidates.add(got.stdout.strip())
    return candidates


def _receipt_handed_over_by_main(
    repo_root, path: str, commit: str, blob: str,
    adopted: dict[tuple[str, str], bool], depth: int = 0,
) -> bool:
    """该提交的 blob 是否由「main 侧的父」逐字交给它（链式放宽，memo 防重）。

    只认「父持同样字节、且父是 origin/main 的祖先或本身也是被 main 交来的」：
    分支自己写出的字节（哪怕 main 曾出版过）没有这样的父，不成立（r9 Spec P1）。

    键含 `blob`：同一 commit 用不同 blob 问会得到不同答案；当前 memo 是每次调用局部量，
    键写全 `(commit, blob)` 后将来提到模块级也不会静默错。

    深度上限 `_DONOR_MAX_DEPTH`：递归深度 = 侧转手链长度。**语义契约是 fail-closed**——
    超限按「不成立」处理（返回 **False** ⇒ 调用方不跳过 ⇒ 判「动过」/内容项判红），
    绝不让 `RecursionError` 裸穿 `receipt_present_check`（r10 Standards P4-1）。
    """
    if depth >= _DONOR_MAX_DEPTH:
        # 保留 `file=sys.stderr`（r11 Standards P4-2 已评估）：诊断类信息走 stderr 更合适，
        # donor 转手链超限在真实仓不可达；不进 `lanes[].output_tail`、不进收据 JSON。
        print(f"donor 转手链超过 {_DONOR_MAX_DEPTH} 跳，按「动过」处理（fail-closed）",
              file=sys.stderr)
        return False
    key = (commit, blob)
    if key in adopted:
        return adopted[key]
    parents = _git_at(repo_root, "rev-list", "--parents", "-n", "1",
                      commit).stdout.split()[1:]
    answer = False
    for parent in parents:
        got = _git_at(repo_root, "rev-parse", f"{parent}:{path}")
        if got.returncode != 0 or got.stdout.strip() != blob:
            continue
        if _git_at(repo_root, "merge-base", "--is-ancestor",
                   parent, "origin/main").returncode == 0:
            answer = True
            break
        if _receipt_handed_over_by_main(
            repo_root, path, parent, blob, adopted, depth + 1,
        ):
            answer = True
            break
    adopted[key] = answer
    return answer


def _receipt_is_main_adoption(
    repo_root, path: str, commit: str, blob: str,
    candidates: set[str], adopted: dict[tuple[str, str], bool],
) -> bool:
    """交付线/内容项同口径跳过判据（#1742）：blob ∈ main 第一父线出版集合 **且** donor 成立。

    两个条件缺一不可、复用同一出版集合枚举（`_receipt_main_published`）与同一 donor 判定
    （`_receipt_handed_over_by_main`）：只问集合没有身份约束（普通提交写出 main 曾出版字节会被
    放行），只问 donor 会把 main merge 后丢弃的 topic 字节放行（其提交是 main 祖先但 blob 从未
    进第一父线）。读失败一律不成立（fail-closed）。
    """
    return blob in candidates and _receipt_handed_over_by_main(
        repo_root, path, commit, blob, adopted,
    )


def _receipt_matches_first_landing(
    repo_root, tested_sha: str, *, include_merges: bool = False,
) -> bool:
    """Reject edits to an attestation after its first committed landing.

    `include_merges`（默认关，既有调用点行为不变）给 `git log` 加 `-m`：默认 git 不对 merge
    提交做 diff，收据首次落地在 merge 冲突解决里时看不到任何 A 提交 ⇒ 恒 False。gen-2 自举
    与 `_in_range_receipt_landings` 同口径，必须能看见 merge 落地。

    #1742：`include_merges=True` 时，若 HEAD blob 与首次落地 blob 不同（交付线 sync merge 逐字
    收下 main 改写过的收据字节），允许**仅当**首次落地后第一父链上对该路径的每一笔 D/M 都
    满足同口径双条件（blob ∈ main 第一父线出版集合 + donor 身份成立，与路径项跳过步共用
    `_receipt_main_published` / `_receipt_handed_over_by_main`）且 HEAD blob 是其中最新一笔的
    blob。普通提交没有持有该 blob 的父 ⇒ donor 不成立 ⇒ 不放行改写后的字节（洗白格 ④
    ⇒ False；洗白格 ① 的 HEAD 回到首次落地字节 ⇒ `original_blob == current_blob` 提前
    返回 True，① 由路径项集合格拒绝）。读失败一律 False（fail-closed）。
    """
    path = f"docs/gate/{tested_sha}.json"
    args = ["log"]
    if include_merges:
        args.append("-m")
    args += ["--diff-filter=A", "--format=%H", "HEAD", "--", path]
    additions = _git_at(repo_root, *args)
    if additions.returncode != 0:
        return False
    commits = [line for line in additions.stdout.splitlines() if line]
    if not commits:
        return False
    # git log is newest-first; the oldest add keeps delete/re-add from replacing the evidence.
    original = _git_at(repo_root, "rev-parse", "--verify", f"{commits[-1]}:{path}")
    current = _git_at(repo_root, "rev-parse", "--verify", f"HEAD:{path}")
    if original.returncode != 0 or current.returncode != 0:
        return False
    original_blob = original.stdout.strip()
    current_blob = current.stdout.strip()
    if original_blob == current_blob:
        return True
    if not include_merges:
        return False
    # #1742 交付线 adoption：以**第一父链上的首次落地**为准。首次落地 blob 就等于 HEAD blob
    # ⇒ 交付线从未动过它（含「分支此前无收据、main 先出版 A 再改写 B、交付线首次 sync merge
    # 落 B」）；否则首次落地后交付线对该路径的**每一笔**改动都须满足同口径双条件
    # （blob ∈ main 第一父线出版集合 + donor 身份成立，与路径项跳过步共用
    # `_receipt_main_published` / `_receipt_handed_over_by_main`），且最新一笔的 blob ==
    # HEAD blob。普通提交没有持有该 blob 的父 ⇒ donor 不成立 ⇒ 不放行改写后的字节
    # （洗白格 ④ ⇒ False；洗白格 ① 的 HEAD 回到首次落地字节 ⇒ `original_blob ==
    # current_blob` 提前返回 True，① 由路径项集合格拒绝）。只问「main 曾出版」也会被普通
    # 提交绕过。读失败一律 False（fail-closed）。
    landings = _git_at(repo_root, "log", "--first-parent", "--no-renames",
                       "--diff-filter=A", "--format=%H", "HEAD", "--", path)
    if landings.returncode != 0:
        return False
    landing_commits = [line for line in landings.stdout.splitlines() if line]
    if not landing_commits:
        return False
    landing_commit = landing_commits[-1]  # newest-first ⇒ 最老的第一父落地
    got = _git_at(repo_root, "rev-parse", f"{landing_commit}:{path}")
    if got.returncode != 0:
        return False
    landing_blob = got.stdout.strip()
    if landing_blob == current_blob:
        return True
    changes = _git_at(repo_root, "log", "--first-parent", "--no-renames",
                      "--diff-filter=DMR", "--format=%H", f"{landing_commit}..HEAD",
                      "--", path)
    if changes.returncode != 0:
        return False
    changed = [line for line in changes.stdout.split() if line]
    if not changed:
        return False
    candidates = _receipt_main_published(repo_root, path)
    adopted: dict[tuple[str, str], bool] = {}
    newest_blob = None
    for commit in changed:  # git log is newest-first
        got = _git_at(repo_root, "rev-parse", f"{commit}:{path}")
        if got.returncode != 0:
            return False
        blob = got.stdout.strip()
        if newest_blob is None:
            newest_blob = blob
        if not _receipt_is_main_adoption(
            repo_root, path, commit, blob, candidates, adopted,
        ):
            return False
    return newest_blob == current_blob


def _receipt_path_was_touched(repo_root, base: str, head: str, tested_sha: str) -> bool:
    """该收据路径在 `base..head` 内是否被本分支的 D 或 M 触碰过（只新增不算）。

    内容合取项（blob == 首次落地 blob）挡不住「改坏 / 删掉之后再写回原字节」：抹掉中间那几笔
    就等于把「收据曾被动过」从审计链上洗掉。这里独立看**路径历史**，任一笔 D/M 都算动过。
    改名由 `--no-renames` 拆成 D+A，由 D 覆盖；`R` 在该口径下永不产出（`_in_range_receipt_landings`
    走 `--diff-filter=A`，改名的新路径作为 `A` 收下，不受影响），过滤里的 `R` 只为与该函数的
    参数形态一致，本判据不依赖它。

    查询分两路，缺一不可：

    · **第一父交付线**（`--first-parent`）：sync merge 保留本侧字节时，merge 相对第二父的差异
      本身就是一笔 `M`，跨父看会把合法形状误判成动过。这里只问「交付线上动过没有」。
      `--first-parent` 已隐含「merge 按第一父出 diff」（git ≥2.43 实测 `-m` 在此恒等），
      所以不带 `-m`；`-m` 的必要性属于 `_in_range_receipt_landings` 与
      `_receipt_matches_first_landing(include_merges=True)`，不在本函数。
    · **分支侧历史**（`--full-history --diff-merges=first-parent --no-patch --not origin/main`）：
      只看第一父会漏掉「把改坏 / 删掉落过的收据放到侧分支、再让 merge 用 `-s ours` 或冲突选
      本侧把编辑丢弃」——交付树回到原字节，中间那几笔只在第二父后面。
      `--diff-merges=first-parent` 是**承重**的那个：让 merge 提交也按第一父出一份 diff。
      `--no-merges` 会把「在侧分支自己的 merge 提交里改坏 / 删掉收据」整段滤掉（r6 P1-1 的
      洗白通道；r5 时代这一维 M20 = 0，无用例）。`--no-patch` 必需：`--diff-merges` 默认会往
      stdout 追加 patch 正文，`--format=%H` 只管提交头，正文会污染 `bool(stdout.strip())`。
      `--full-history` 在本函数的**侧查询**上不承重（r6 实测 M21 = 0）：r6 起换成
      `--diff-merges=first-parent` 后 merge 会出 diff、提交不再 TREESAME，默认路径简化剪不掉
      东西。本查询在无 `--diff-merges` 的 git 上会 rc≠0 ⇒ 判『动过』（fail-closed，合法 gen-2
      分支会死锁）；**真正的版本下限是 git ≥ 2.31**（`--diff-merges=first-parent` 的引入版本），
      不是 `--full-history`。
      ⚠ `--full-history` 在**跳过步的候选集合枚举**上**已被 `--first-parent` 完全覆盖**
      （r10 实测 M30 = 0 failed：单删它一格不红）。保留它是跨 git 版本的 belt-and-braces
      与 r9 语义连续性，**不是牙齿**：见下。
      命中提交还要过一道**收下 main 字节**的跳过步（#1742 起两路口径**分列**，见
      `_receipt_is_main_adoption` / `_receipt_path_was_touched` 实现）：
        · **第一父交付线命中**（严格双条件）：该提交在该
          路径的 blob ∈ `origin/main` 第一父线出版过的字节（`git log --first-parent
          --full-history --format=%H origin/main -- path` 逐笔 `rev-parse <c>:<path>`），
          **且** donor 身份成立（该 blob 由「main 侧的父」逐字交给它，链式、memo，见
          `_receipt_handed_over_by_main`）。普通提交（无持有该 blob 的父）写出 main 曾出版
          字节或拷走 main 当前字节均不跳过（AC2 洗白格 ①/④）。
        · **分支侧历史命中**（严格双条件，与第一父交付线同口径）：blob ∈ 同一出版集合，
          **且** donor 身份成立。#1743（2026-12-23 裁决选项 A）已删除 r6 起的
          `current_main_blob` 例外：普通提交（无持有该 blob 的父）拷走 `origin/main` 当前
          字节一律判动过（单调判红：main 改写同一收据前后同判 `violations`，同一 HEAD
          不再由 `attested` 翻 `violations`；替代合法路径是 merge/donor 交接）。
      两个集合/身份条件的由来：
        ① 该提交在该路径的 blob ∈ `origin/main` **第一父线上**出版过的字节
           （`git log --first-parent --full-history --format=%H origin/main -- path`
           逐笔 `rev-parse <c>:<path>`；被 main merge 进来却又丢弃的侧支提交**不算**出版）；
        ② 该字节是**由一个「main 侧的父」逐字交给它的**（donor 身份，链式、memo；
           见模块级 `_receipt_handed_over_by_main`）。
      用「main 历史线上的字节」而不是「main 现在的字节」：长生命周期分支先 sync 收下 main
      当时写的字节、之后 main 又原地改写同一张收据两次、分支再 sync 一次，只用当前 blob 比会
      把这笔历史的旧基准判掉、把合法形状误判成动过（r7 P2-1；同一 HEAD 会随 main 前进由
      attested 翻成 violations）。
      枚举**以 `--first-parent` 为界**（被 main merge 进来又丢弃的侧支提交**不算**出版），
      `--full-history` 在此之上**不再改变集合**（r10 实测：`pruned_legal` 场景下 `--first-parent`
      已命中 main 自己的两笔提交，`--full-history` 多出的只是一笔持同一 blob 的侧支提交）。
      `--first-parent` 是 **k1/k4 的唯一承重点**：去掉它（M32）⇒ 3 钉（k1/k4 与交付线
      丢弃 topic 同类钉）。P2 单调性钉
      （`pruned_legal` 的 `flip` 形状）则由两条 flag 的**析取**保护——单删 `--full-history`
      （M30）⇒ **0 格**，单删 `--first-parent`（M32）⇒ **不含** P2 钉，**两条同时去掉**
      （M33）⇒ P2 钉。任一条在位即可，所以不能说「承重迁移到了 `--first-parent`」。
      **不能**只问「字节是否曾被 main 出版」：那没有身份约束，分支自己用**普通提交**写出
      main 曾出版、现已替换掉的字节（含 main 曾出版过的 FAIL 字节）会被当成 adoption 放行
      （r9 Spec P1 的两条洗白格）。也**不能**用「该提交的第二父的 blob」：第二父同样没有身份
      约束，「scratch 分支改坏 → 侧分支 merge 收下 → 交付线解回原字节」与多级转手链都会被
      放行（r8 Spec P1-1 的两条洗白格）。
      「main 当前 blob」例外已于 #1743（2026-12-23 裁决选项 A）**删除**：侧分支用普通提交
      拷走 main 当前字节时，其父并不持有该字节（donor 判定为 False），保留例外会让同一 HEAD
      随 main 改写由 `attested` 翻 `violations`（不单调，已知边界⑤）。删除后普通提交拷贝
      一律判红，单调且无时间维、不新增信任根；机械钉见
      `test_second_receipt_bootstrap_plain_copy_of_main_current_bytes_stays_red_after_origin_main_advances`
      （stage1/stage2 皆 `violations`）。
      本跳过步是承重的（#1743 矩阵实测，本树 120 例）：删掉整步（M22）⇒ 5 钉转红（3 条 adopt
      钉 + P2 单调性钉 + donor 深度上限钉）；把集合换回「该提交的第二父」（M27）⇒ 3 钉转红
      （k1/k4 与交付线丢弃 topic 同类钉）；删掉 donor 判定（M29）⇒ 7 钉转红（2 条 P1 洗白格钉
      + 2 条 #1743 回归钉 + 交付线普通提交改写 main 钉 + 伪造时间钉 + 深度上限钉）；候选集合
      枚举去掉 `--full-history` ⇒ **0 格**（M30 = 0）；去掉 `--first-parent`（M32）⇒ 3 钉
      （k1/k4 与交付线丢弃 topic 同类钉）；两条 flag **都**去掉（M33）⇒ 1 钉（P2 单调性钉）
      ⇒ 该钉由两条 flag 的析取保护。
      **读失败 fail-closed**：`git log` / 逐笔 `rev-parse` / `merge-base --is-ancestor` 读不到
      ⇒ 该候选（或该 donor）不成立；集合为空 ⇒ 一律按「动过」处理。
      `--not origin/main` 排除「已被 main 收下的提交」；实测它不是本判据的承重点（起点本身就是
      `merge-base(origin/main, HEAD)`，main 侧提交通常不在区间内），保留它是为了语义自洽与
      跨 git 版本一致，别把它当牙齿。

    作用域定义与读失败是两件事：`origin/main` 在调用前已由 `merge-base(origin/main, HEAD)`
    解析成功（同一 `repo_root`，否则 `receipt_present_check` 早已返回 error），所以这里两路
    任一 **读失败 ⇒ True**（按"动过"处理，fail-closed），不存在「作用域缺失被静默当成空集」。
    `<commit>:<path>` 的 `rev-parse` 读不到时**不跳过**（按动过处理）。
    """
    path = f"docs/gate/{tested_sha}.json"
    first_parent = _git_at(
        repo_root, "log", "--first-parent", "--no-renames", "--diff-filter=DMR",
        "--format=%H", f"{base}..{head}", "--", path,
    )
    if first_parent.returncode != 0:
        return True
    first_parent_hits = [c for c in first_parent.stdout.split() if c]
    side = _git_at(
        repo_root, "log", "--full-history", "--diff-merges=first-parent", "--no-patch",
        "--no-renames", "--diff-filter=DMR", "--format=%H", f"{base}..{head}",
        "--not", "origin/main", "--", path,
    )
    if side.returncode != 0:
        return True
    side_hits = [c for c in side.stdout.split() if c]
    if not first_parent_hits and not side_hits:
        return False
    # 收下 main 字节的候选集合 = `origin/main` **第一父线上**出版过的字节（共用
    # `_receipt_main_published`）。`--first-parent` 必带（r10 Spec P1）：被 main merge 过但
    # 丢弃的 topic 字节不在集合内（r10 Spec 的 k1/k4 两格）。`--full-history` 在此组合下不改变
    # 集合（r10 M30 = 0），保留是跨 git 版本的 belt-and-braces 与 r9 语义连续性；P2 单调性钉
    # 由两条 flag 的析取保护（M32 打掉 k1/k4 与交付线丢弃 topic 同类钉、不含 P2 钉，
    # M33 才打掉 P2 钉），k1/k4 唯一承重点是
    # `--first-parent`。读失败 ⇒ 缺项；集合为空 ⇒ 一律判动过（fail-closed）。
    candidates = _receipt_main_published(repo_root, path)
    adopted: dict[tuple[str, str], bool] = {}
    # 第一父交付线命中（#1742）：补与侧路同口径的跳过步（main 出版集合 + donor 双条件，
    # 共用上面同一枚举与同一 donor 判定）。合法 sync merge 逐字收下 main 改写过的字节即跳过；
    # 普通提交没有持有该 blob 的父 ⇒ donor 不成立 ⇒ 判动过（洗白格 ①/④）。
    for commit in first_parent_hits:
        theirs = _git_at(repo_root, "rev-parse", f"{commit}:{path}")
        if theirs.returncode != 0:
            return True
        blob = theirs.stdout.strip()
        if _receipt_is_main_adoption(
            repo_root, path, commit, blob, candidates, adopted,
        ):
            continue
        return True
    # 分支侧历史命中（#1743 选项 A）：跳过条件放过「收下 **main 交来的**字节」，两个条件
    # 缺一不可：① 命中提交在该路径上的 blob ∈ main 第一父线出版集合；② 该字节由「main 侧的
    # 父」逐字交给它（donor 身份，链式）。普通提交（无持有该 blob 的父）拷走 main 当前字节
    # 也不跳过——r6 起的 `current_main_blob` 例外已按 #1743 裁决删除（单调判红：main 改写
    # 前后同判 violations，替代合法路径是 merge/donor 交接）。读失败 ⇒ 该候选/donor 不成立。
    for commit in side_hits:
        if commit in first_parent_hits:
            # 第一父命中已按交付线口径判过（通过才会走到这里）⇒ 不重复判。
            continue
        theirs = _git_at(repo_root, "rev-parse", f"{commit}:{path}")
        if theirs.returncode != 0:
            return True
        blob = theirs.stdout.strip()
        if _receipt_is_main_adoption(
            repo_root, path, commit, blob, candidates, adopted,
        ):
            continue
        return True
    return False


def tail_is_docs_or_receipts(repo_root, t: str) -> bool:
    """形状④条件③：`t..HEAD` 里**每一笔**提交要么纯 docs、要么纯收据落盘（fail-closed）。

    逐笔判（不是对 `t..head` 整体取一次 diff）：整体 diff 会把「先加代码、后删代码」洗成
    空改动面；逐笔判则任一笔不满足 ⇒ ④ 对该 t 不成立。取不到提交列表 ⇒ False。
    空提交（`changes == []`，`--allow-empty`）也不算纯 docs / 纯收据 ⇒ ④ 对该 t 不成立；
    后果是**该 t 的 ④ 整体失效**（不是"多跑一次全量"），与票面「每一笔提交都是纯 docs 或
    纯收据落盘」字面一致。

    按 `(repo_root, t, HEAD)` 记忆化（r3 P3）：④ 对每笔 c 都遍历候选 t，同一 t 会被重算
    一遍 `rev-list` + 逐笔 `diff-tree`；#1553 的副本实测 tail 被调 3125 次。HEAD 进 key 是
    **正确性**要求而非性能：只按 (repo_root, t) 缓存时，同一进程里 HEAD 前进后再问会命中
    旧答案 ⇒ fail-open（tail 里新进的代码提交看不见）。
    """
    head = _git_at(repo_root, "rev-parse", "HEAD").stdout.strip()
    return _tail_is_docs_or_receipts_cached(repo_root, t, head)


@functools.cache
def _tail_is_docs_or_receipts_cached(repo_root, t: str, head: str) -> bool:
    """`tail_is_docs_or_receipts` 的记忆化体；`head` 只用于让缓存随 HEAD 失效。"""
    rev = _git_at(repo_root, "rev-list", f"{t}..HEAD")
    if rev.returncode != 0:
        return False
    for c in (x for x in rev.stdout.split("\n") if x.strip()):
        changes = commit_file_changes(repo_root, c)
        # 第二个析取项是第一个的严格子集（`docs/gate/<sha>.json` 也命中 docs 判据、`A` ⊂ `A/M`）；
        # 照票面「复用既有两判据」的口径保留，不是互斥分支。
        if not (is_pure_docs_commit(changes) or is_pure_receipt_landing(changes)):
            return False
    return True


def receipt_present_check(repo_root=None, bootstrap_sha=None,
                          *, _allow_current_full_run_receipt: bool = False) -> ReceiptCheckResult:
    """收据在场检查（#1338 改动 3 / #1553 形状④ / #1555 台账绑定），返回结构化状态与可读详情。

    对 `merge-base(origin/main, HEAD)..HEAD` 里每笔**非纯 docs、非纯收据落盘**、且晚于 bootstrap
    B 的提交 c：HEAD 树里必须有可用的 `docs/gate/<t>.json`，t 是 c 的**被测树**，接受四种形状
    （①②③ 见下，④ 另起一段）：
    ① t = c 自身；②（§8.1 传递）t = 第一父 p 且 p..c 的差异是 docs-only；③ t != c、t 在本区间内、
    c 是 t 的祖先，且 c..t 的最终差异仅为 docs-only（含同一冻结树 `c^{tree} == t^{tree}`）。这允许
    完整重跑后以新收据重新认证代码树，同时禁止未重跑的账本漂移继续引用旧指纹（#1555 绑定口径）。

    ③ 落地票面对 t 的定义（"t 是 c 的被测树"，t = c 与 t = 父+传递只是实例）：字面只认
    "t = c 或父"会要求**每笔代码提交各跑一次门禁**，与改动标题"每棵冻结树只跑一次全量"及
    PR #1336 的既有实践（7 笔代码提交、1 枚冻结 tip 读数）冲突。merge commit 不需特判：同步合并
    的树真被测过就有后代读数，没测过的新树照旧红（SDD §8.1 的 fail-closed 语义）。找不到 = 违规。

    ④（#1553，用户 2026-10-23 亲裁 A 案）补的正是上面这条的**多提交分支**形态：③ 要求 c 与 t
    是同一棵树，而多笔代码提交逐笔改树 ⇒ ③ 覆盖不到。t 在区间内、c 是 t 的祖先、且 t..HEAD 逐笔
    纯 docs / 纯收据落盘 ⇒ c 由 t 的收据覆盖（条件③）。它的**后果**是"不必为每笔中间提交各跑一次
    全量"，与 PR #1336（7 笔代码提交、1 枚冻结 tip 读数）、此后各波集成实践及 SDD §8.1 读数传递
    规则同源。
    ⚠ ④ 认的是**提交图关系**（c 是 t 的祖先 + tail 安静），**不**验"c 的改动仍留在 t 的树里"：
    c 的改动若在 tail 之前被回滚掉，其净效果不在被测树内 —— 这属可接受的语义（回滚掉的代码本就不
    进最终树），但别把 ④ 读成内容包含证明。
    ⚠ 条件②（c 是 t 的祖先）由 ①+③ 蕴含，删掉不改判定（短路优化）：满足 ① 而不满足 ② 的 t，
    必有 c ∈ `t..HEAD`，而 c ∈ scope 非纯 docs ⇒ ③ 已经 False。用例
    `test_shape4_condition2_is_implied_by_conditions_1_and_3` 把这条链子钉住。

    首张收据自举（#1663，仅 `_allow_current_full_run_receipt=True` 即本地落盘型全量跑时生效）：
    本分支区间**从未落过任何收据**（一笔新增 `docs/gate/*.json` 都没有）且 HEAD 收据扫描可信
    ⇒ 本次跑即将落盘的 HEAD 收据就是本分支第一张，按形状④覆盖区间内全部违规（违规都来自
    `base..HEAD` 的 `rev-list`，全是 HEAD 的祖先，`HEAD..HEAD` 尾判为空）。这修的是「≥2 笔无
    收据代码提交的分支出生不了第一张 PASS 收据」的自指死锁：逐笔传递（上面 ①②③）要求每笔违规
    的树 == HEAD 树，只有最后一笔满足 ⇒ 旧判据在多笔分支上不可达。

    前置条件刻意**不看"HEAD 树里现存的有效收据"**（#1663 P1-1）：那个集合由分支自己说了算——
    删掉、或把 `passed != total` 改坏，就能清零。判据落在**落地历史**（`_in_range_receipt_landings`）
    与**扫描可信**（`_head_tree_receipts_scan` 的第二个返回值，#1663 P1-2）上：区间内落过收据
    （哪怕后来被删/改坏）= 已有收据，自举关闭，按「陈旧覆盖」判红；收据读不出来 = 状态未知，
    同样判红（不把"读不到"当"没有"）。这两种状态都由
    `test_gate0_receipt_present.py` 的删/改两条用例钉住。CI / 局部跑拿不到该 flag（不会落盘）
    ⇒ 仍按已提交收据硬口径执法（AC3）。

    第二代自举（#1692，同一 flag 门槛）：区间内**已有**扫描有效的收据、本次违反里**至少一笔
    是 stale-ledger**（候选收据存在，只是其绑定的台账指纹被其后新增的台账行改掉）、落地历史
    可读、**且区间内落过的每一张收据都还在、且路径没有被本分支的 D 或 M 触碰过**（第一父
    交付线 + 分支侧历史两路；改名按 `--no-renames` 拆成 D+A，由 D 覆盖）⇒ 本次跑
    落盘的 HEAD 收据按形状④刷新这些 stale 覆盖。这一条修的是「收据落地 → 台账漂移 → 又进
    无收据代码提交」的自锁。

    ⚠ 有效范围（如实披露）：`attested` 是**整跑级**结论，一次放行覆盖本次全部违规，所以
    "落过就必须没被动过"是必需的合取项——否则只要另有一张在场收据制造 stale，删掉/藏掉自己
    落过的收据就能把 6/7 洗成 7/7。反过来，只要例行台账归属行（每张票都做）落地，收据就会
    stale，此时本判据实际只要求「本次完整全绿全量跑」，并不再单独区分"收据新鲜、其后又进
    代码提交"的完整性形状——stale 不是完整性形状的替身，这条放宽面由
    `test_second_receipt_bootstrap_attests_after_a_routine_ledger_row` 登记为语义。
    另需知情的两条口径：
      · `attested` 覆盖 `merge-base(origin/main, HEAD)..HEAD` 的**全部**违规，**含 sync merge
        纳入的 main 侧提交**——main 侧提交的收据责任在 main，本分支不因纳入了它们而承担收据
        义务；但这也意味着本分支的一张 HEAD 收据会把它们一并放行（口径不一致已如实登记，
        排除需另立评估）。
      · 「落过就必须没被动过」判的是**本分支**的 D/M：`--first-parent` 交付线 + 分支侧历史
        （`--full-history --diff-merges=first-parent --no-patch --not origin/main`）两路取并。
        前者避免把 sync merge 保留本侧字节误判成动过，后者盯住「把改坏 / 删除放到侧分支、再让
        merge 丢弃」这条洗白路线。侧路**必须能看见 merge 提交**：`--no-merges` 会把「在侧分支
        自己的 merge 提交里改坏 / 删掉收据」整段滤掉（r6 P1-1）。
      · 侧路的跳过条件放过「收下 **main 交来的**字节」，两个条件缺一不可：① 命中提交在该
        路径上的 blob ∈ `origin/main` **自己历史线上**出现过的字节（
        `git log --first-parent --full-history --format=%H origin/main -- <path>` 逐笔
        `rev-parse`；被 main merge 进来又丢弃的侧支提交**不算**出版）；② 该字节由**一个
        「main 侧的父」逐字交给它**（donor 身份，链式）。#1743（2026-12-23 裁决选项 A）
        删除了 r6 起的 `current_main_blob` 例外：普通提交（无持有该 blob 的父）拷走 main
        当前字节不再跳过（与第一父交付线同口径）。
        读失败 ⇒ 该候选/donor 不成立；集合为空 ⇒ 不跳过（fail-closed）。
        用「main 历史线上的字节」而不是「main 现在的字节」：长生命周期分支先 sync 收下 main
        当时的字节、之后 main 又原地改写同一张收据、分支再 sync 时旧基准已不在 `origin/main`
        的 tip 上，只用后者会把合法形状误判成动过（r7 P2-1）。枚举**以 `--first-parent` 为界**：
        默认路径简化会把「main 真的出版过、后来被一笔 TREESAME merge 换掉」的提交剪掉 ⇒ 合法
        分支收下的旧字节被判红，且集合随 main 前进而缩小 ⇒ 同一 HEAD 由 attested 翻 violations
        （r9 Spec P2）。r10 起 `--first-parent` 是 k1/k4 的唯一承重点（M32 ⇒ 3 钉：k1/k4 与
        交付线丢弃 topic 同类钉）；
        P2 单调性钉由两条 flag 的**析取**保护（M30 = 0、M32 不含它、M33 = 1 才是它）；
        `--full-history` 单删不改变集合。**也不能只问「字节是否曾被 main 出版」**：它没有身份约束，分支自己用
        普通提交写出 main 曾出版、现已替换掉的字节（含 FAIL 字节）会被放行（r9 Spec P1）。
        **也不能**取「该提交第二父的 blob」：第二父同样没有身份约束，scratch 分支改坏后由侧
        分支 merge 逐字收下、多级转手链都会被放行（r8 Spec P1-1 的两条洗白格，
        `..._stays_red_when_a_side_merge_adopts_a_sibling_branchs_bytes` 钉住）。**已知边界**：
        ① 若 main **在第一父线上出版过**坏字节、而交付线保留了自己的原字节，这条会被跳过 ⇒
        仍 `attested`（r6 只在「main 的坏字节仍在 tip」变体上实测过；r8 起「main 后来把坏字节
        改好」的变体同样跳过）。按上面已登记的口径「main 侧提交的收据责任在 main」处理，不
        当作本分支的编辑。**注意范围**：这里的「出版」= 出现在 `origin/main` 的**第一父线**上；
        「main merge 过某分支但把内容丢弃」的侧支提交**不在**此列（r10 Spec P1 已把它判红）。
        ② **#1742 已修复**：交付线（第一父链）命中补上与侧路**同口径**的跳过步（共用同一个
        出版集合枚举 `_receipt_main_published` 与同一 donor 判定 `_receipt_handed_over_by_main`：
        收下 blob ∈ main 第一父线出版集合 + donor 身份成立，fail-closed），gen-2 自举的**内容项**
        （`_receipt_matches_first_landing(include_merges=True)`）对交付线 adoption 也按同一双条件
        判定（首次落地后交付线对该路径的每一笔改动都须为 main adoption，且 HEAD blob 为最新一笔
        的 blob）。合法 sync merge 逐字收下 main 改写过的收据字节 ⇒ 两项皆成立、整体 `attested`；
        普通提交（无持有该 blob 的父 ⇒ donor 不成立）自己写出 main 曾出版字节仍判红（洗白格
        ①/④）。交付线跳过步不带任何 `current_main_blob` 例外；#1743 删除侧路例外后两路
        同口径（交付线是语义上的第一道闸）。机械钉：
        `..._survives_a_delivery_sync_merge_adopting_main_bytes` /
        `..._survives_a_delivery_sync_merge_whose_first_landing_is_main_bytes`（合法形状），
        `..._stays_red_when_a_delivery_plain_commit_writes_replaced_main_bad_bytes` /
        `..._stays_red_when_a_delivery_merge_adopts_a_sibling_branchs_bytes` /
        `..._stays_red_when_delivery_merge_adopts_a_discarded_topics_fail_bytes` /
        `..._stays_red_when_a_delivery_plain_commit_rewrites_to_main_bytes`（洗白格 ①–④）与
        `..._stays_red_when_the_delivery_content_term_read_fails`（内容项读失败 fail-closed）。
        ③ 被交付线逐字收下的「出生即 FAIL」收据不阻断 gen-2 自举（Standards r8 P4-1，r0 起
        既存，与跳过步无关：删掉整个跳过步也改不动它）。
        ④ 第一父交付线的**命中**分支在 #1742 前被侧路完全覆盖（Standards r9 P4-1 实测
        M28 = 0 failed）；#1742 给它补上同口径跳过步（②）后两路各自独立判定：第一父路不跳过
        ⇒ 判动过，即使侧路会跳过也一样（交付线是语义上的第一道闸）。
        ⑤ **#1743 已修复（2026-12-23 裁决选项 A：删例外，单调判红）**：侧分支用普通提交
        拷走 `origin/main` 当前字节不再跳过（`current_main_blob` 例外已删除），普通提交拷贝
        一律判动过，须走 merge/donor 交接才是合法路径（同一形状改用 merge 收下，donor=True
        ⇒ 单调 `attested`）。修复前该形状不单调：main 原地重写同一张收据后同一 HEAD 由
        `attested` 翻 `violations`（r10 P2 / Standards S-1，四树实测：r6 翻、r7 翻、r8 不翻、
        r9 起翻）；直接原因是旧例外判 main **当前** blob、main 一动即失效，而普通提交无持有
        该字节的父 ⇒ donor 恒 False ⇒ 无物接住。修复前红证（stage1 `attested` / stage2
        `violations`）已落盘为基线，本仓提交历史可查。修复后单调：stage1/stage2 皆
        `violations`（HEAD 不动），无时间维、无新增信任根。机械钉：
        `..._plain_copy_of_main_current_bytes_stays_red_after_origin_main_advances`
        （回归钉，stage1/stage2 皆 `violations`）；原 `survives_a_side_branch_plain_commit_copying_origin_mains_receipt`
        钉已同口径改写为回归钉（期望判红，不再是合法对照）
        `..._stays_red_when_a_side_branch_plain_commit_copies_origin_mains_receipt`，断言
        `violations`。
    删掉 / 藏掉 / 改坏区间内收据的现场没有本地自举出口，包括「改坏或删掉之后再写回原字节」，
    也包括「把改坏 / 删除 / 恢复原字节放到侧分支上、甚至放进侧分支自己的 merge 提交里，再让
    交付线 merge 丢弃」——两路取并后都判红（`--diff-merges=first-parent` 让侧路的 merge 提交
    可见；r6 补的 `..._stays_red_when_a_side_merge_*` 三条钉和 `..._side_branch_edit_back_*`
    钉住这几种形态）。**限定**：侧路命中提交若收下的字节属于「main 出版过的字节集合」则跳过
    （见上），所以「改坏字节经**侧分支 merge 逐字收下**后再被交付线丢弃」这类跨分支转手
    不在本宣称范围内——它由该字节与 main 历史线字节集合 **以及 donor 身份** 共同裁定；r8 起
    `..._stays_red_when_a_side_merge_adopts_a_sibling_branchs_bytes` 与
    `..._stays_red_when_a_sibling_adoption_chain_repeats` 钉住「收的是**兄弟分支**的字节
    ⇒ 仍判红」。保留的完整性角见
    `test_second_receipt_bootstrap_requires_an_in_range_valid_receipt` /
    `..._requires_an_in_range_valid_receipt_on_tamper` /
    `..._stays_red_when_a_landed_receipt_was_deleted` /
    `..._stays_red_when_a_landed_receipt_was_tampered` /
    `..._stays_red_when_a_deleted_receipt_is_readded_verbatim` /
    `..._stays_red_when_a_tampered_receipt_is_reverted_verbatim` /
    `..._stays_red_when_a_side_branch_tamper_is_discarded` /
    `..._stays_red_when_a_side_branch_delete_is_discarded` /
    `..._stays_red_when_a_side_branch_fail_receipt_is_discarded` /
    `..._stays_red_when_a_side_branch_receipt_is_discarded` /
    `..._stays_red_when_a_side_merge_tampers_the_receipt` /
    `..._stays_red_when_a_side_merge_deletes_the_receipt` /
    `..._stays_red_when_a_side_merge_writes_fail_receipt` /
    `..._stays_red_when_a_side_branch_edit_back_is_discarded` /
    `..._survives_a_side_merge_that_adopts_origin_mains_receipt` /
    `..._survives_a_side_merge_that_adopts_an_older_origin_mains_receipt` /
    `..._stays_red_when_a_side_merge_adopts_a_sibling_branchs_bytes` /
    `..._stays_red_when_a_sibling_adoption_chain_repeats`）；票面方向 1 的
    「区间内至少有张在场收据」字面过宽，会把 7 条 `test_bootstrap_stays_red_*` 的 before 态
    一并翻绿。
    """
    repo_root = repo_root or REPO_ROOT
    mb = _git_at(repo_root, "merge-base", "origin/main", "HEAD")
    base = mb.stdout.strip()
    if mb.returncode != 0 or not base:
        return ReceiptCheckResult(
            False, f"cannot determine merge-base: {(mb.stderr or mb.stdout).strip()[:200]}",
            False, "error",
        )
    bootstrap = bootstrap_sha or receipt_bootstrap_sha(repo_root)
    if not bootstrap:
        return ReceiptCheckResult(
            False, ('cannot locate receipt-present bootstrap commit'
                    '（scripts/gate0.py 的历史里找不到 "receipt-present"）'),
            False, "error",
        )

    rev = _git_at(repo_root, "rev-list", f"{base}..HEAD")
    if rev.returncode != 0:
        return ReceiptCheckResult(False, f"cannot list commits: {rev.stderr.strip()[:200]}",
                                  False, "error")
    commits = [x for x in rev.stdout.split("\n") if x.strip()]
    range_set = set(commits)
    try:
        current_ledger = review_ledger_sha256(repo_root, "HEAD")
    except (OSError, ValueError) as exc:
        return ReceiptCheckResult(False, f"cannot fingerprint HEAD review ledger: {exc}",
                                  False, "error")

    scope = []
    for c in commits:
        if c == bootstrap:
            continue
        if _git_at(repo_root, "merge-base", "--is-ancestor", bootstrap, c).returncode != 0:
            continue  # 早于 bootstrap（规则存在之前的提交 / 在途 PR）⇒ 范围外
        changes = commit_file_changes(repo_root, c)
        if is_pure_docs_commit(changes) or is_pure_receipt_landing(changes):
            continue  # 票面明示的两类豁免
        scope.append(c)

    receipts, receipts_scanned = _head_tree_receipts_scan(repo_root)
    # #1663 首张收据自举：分支区间里**从未落过**收据 ⇒ 本次全绿全量跑即将落盘的那张 HEAD 收据
    # 就是本分支的第一张（`write_reading` 键=HEAD）。它按形状④覆盖区间内全部违规：每笔违规都是
    # HEAD 的祖先，且 `HEAD..HEAD` 尾判为空。分支**已有**收据时不开这条，否则「已有收据之后的
    # 陈旧覆盖」会被一并放开（#1663 AC5(ii) / AC6 要挡的同义放松）。
    # 这里的 `in_range_receipts` 只是"现存且有效"的那一份，**不能单独当自举前置**（#1663 P1-1）：
    # 删掉 / 改坏即可清零。真正的前置见下方 `_in_range_receipt_landings` + `receipts_scanned`。
    in_range_receipts = [
        t for t in receipts if t in range_set and receipts[t].get("valid", False)
    ]
    violations = []
    stale_ledger_violations = []
    modified_receipt_violations = []
    for c in scope:
        parents = _git_at(repo_root, "rev-list", "--parents", "-n", "1", c).stdout.split()[1:]
        p1 = parents[0] if parents else None
        candidates: list[str] = []
        if receipts.get(c, {}).get("valid", False):
            candidates.append(c)
        if (p1 is not None and receipts.get(p1, {}).get("valid", False)
                and transfer_diff_docs_only(repo_root, p1, c)):
            candidates.append(p1)

        c_tree = _git_at(repo_root, "rev-parse", f"{c}^{{tree}}").stdout.strip()
        for t in receipts:
            if t == c or t not in range_set or not receipts[t].get("valid", False):
                continue
            if _git_at(repo_root, "merge-base", "--is-ancestor", c, t).returncode != 0:
                continue
            t_tree = _git_at(repo_root, "rev-parse", f"{t}^{{tree}}").stdout.strip()
            if c_tree and t_tree and (
                c_tree == t_tree or transfer_diff_docs_only(repo_root, c, t)
            ):
                candidates.append(t)

        # Old-format receipts derive their baseline from the tested tree. Every receipt must
        # still match the current committed ledger, otherwise a docs-only edit silently preserves
        # stale evidence.
        matching_ledger = [
            t for t in candidates
            if receipts[t].get("ledger_sha256") == current_ledger
        ]
        modified_receipts = [
            t for t in matching_ledger
            if not _receipt_matches_first_landing(repo_root, t)
        ]
        acceptable = any(
            t not in modified_receipts
            for t in matching_ledger
        )
        stale_only = bool(candidates) and not matching_ledger
        if not acceptable:
            # ④ 分支冻结 tip 覆盖（#1553）：t 在区间内、c 是 t 的祖先、且 t..HEAD 逐笔纯 docs /
            # 纯收据落盘 ⇒ c 的代码已被 tip 那棵被测树包含。条件不成立 ⇒ 不认（fail-closed）。
            # 注意形状③与④**不可互推**：③ 只要求同一棵树、不看 tail，④ 只看 tail、不要求同树
            # ⇒ 上面 ③ 的循环不能因为有了 ④ 就删。
            for t in receipts:
                if t == c or t not in range_set or not receipts[t].get("valid", False):
                    continue
                if _git_at(repo_root, "merge-base", "--is-ancestor", c, t).returncode != 0:
                    continue
                if tail_is_docs_or_receipts(repo_root, t):
                    acceptable = True
                    break
        if not acceptable:
            subject = _git_at(repo_root, "log", "-1", "--format=%s", c).stdout.strip()
            violations.append((c, subject))
            if stale_only:
                stale_ledger_violations.append((c, subject))
            elif modified_receipts:
                modified_receipt_violations.append((c, subject))

    # 首周 warn-only（#1338）：从 bootstrap 提交时间起 7 天内只告警不红；日期解析失败 ⇒ 不宽限。
    warn_only = False
    when = _git_at(repo_root, "log", "-1", "--format=%cI", bootstrap).stdout.strip()
    try:
        warn_only = (datetime.now().astimezone()
                     < datetime.fromisoformat(when) + timedelta(days=7))
    except ValueError:
        warn_only = False

    detail = [f"receipt-present（#1338 改动 3 / #1553 形状④）：base={base[:12]} bootstrap={bootstrap[:12]} "
              f"范围 {len(commits)} 笔 / 被查 {len(scope)} 笔 / 违规 {len(violations)} 笔"
              + ("（首周 warn-only）" if warn_only else "")]
    # #1598：warn-only 期违规行加行内前缀，单行自证不计数（#1578 诊断实录：无前缀时与
    # coverage 车道的同形行混在一份日志里，grep "missing receipt" 会把不计数行当阻断项）。
    # 转硬口径（宽限结束）后前缀自然消失。
    prefix = "warn-only " if warn_only else ""
    for sha, subject in violations:
        if (sha, subject) in stale_ledger_violations:
            detail.append(f"{prefix}stale ledger fingerprint for {sha[:12]} {subject}")
        elif (sha, subject) in modified_receipt_violations:
            detail.append(f"{prefix}receipt changed after first landing for {sha[:12]} {subject}")
        else:
            detail.append(f"{prefix}missing receipt for {sha[:12]} {subject}")
    head = _git_at(repo_root, "rev-parse", "--verify", "HEAD^{commit}")
    if (violations and _allow_current_full_run_receipt
            and head.returncode == 0 and head.stdout.strip()):
        head_sha = head.stdout.strip()
        head_tree_proc = _git_at(repo_root, "rev-parse", f"{head_sha}^{{tree}}")
        head_tree = head_tree_proc.stdout.strip()
        # ① 逐笔传递（#1555）：每笔违规的树都等于 HEAD 树、或其后的差异仅 docs —— 单笔分支
        #    （c == HEAD）天然成立。
        per_commit_transfer = all(
            _git_at(repo_root, "merge-base", "--is-ancestor", sha, head_sha).returncode == 0
            and (
                _git_at(repo_root, "rev-parse", f"{sha}^{{tree}}").stdout.strip() == head_tree
                or transfer_diff_docs_only(repo_root, sha, head_sha)
            )
            for sha, _subject in violations
        )
        # ② 首张收据自举（#1663）：本分支区间内**从未落过收据** ⇒ 本次跑落盘的 HEAD 收据就是本分支
        #    的第一张，按形状④覆盖区间内全部违规（它们都是 HEAD 的祖先，`HEAD..HEAD` 尾判为空）。
        #    判据是两个机械前提，任缺其一都不自举：
        #      · `receipts_scanned`：HEAD 收据扫描成功。读失败 ⇒ 状态未知 ⇒ 判红（#1663 P1-2，
        #        不能把「读不到」当「没有」）；
        #      · 区间内**没有**收据落盘提交：删掉/改坏那张收据也抹不掉落地历史（#1663 P1-1），
        #        那正是「已有收据之后的陈旧覆盖」，必须继续判红（#1663 AC5(ii)）。
        #    `in_range_receipts`（现存且有效）一并要求，挡住"收据在 base 之前落地、文件名却指向
        #    区间内提交"这种病态构造。
        #    CI / 局部跑拿不到 `_allow_current_full_run_receipt=True`（不会落盘），不在此列（AC3）。
        # ③ 第二代自举（#1692）：区间内已有收据、且本次全绿全量跑要落盘的 HEAD 收据能按形状④
        #    刷新它们——只放行**台账漂移**这一可机械判定的形状：至少一笔违规是 stale-ledger
        #    （候选收据存在且扫描有效，只是它绑定的台账指纹被其后新增的台账行改掉）。票面方向 1
        #    的「区间内至少有张在场收据」字面过宽，会把 7 条 `test_bootstrap_stays_red_*` 的
        #    before 态一并翻绿。
        #    另加两条合取项，都只验「落过的收据**没被动过**」、不验是否仍有效（stale 收据本就
        #    不是有效收据，拿 `in_range_receipts` 作包含域会让第二代现场自己判红 = 修复失效）：
        #      · 内容：每张落过的收据仍与**首次落盘时的内容**一致（`_receipt_matches_first_landing`，
        #        带 `-m` 以看见 merge 落地；#1742 起首次落地后交付线若经同口径双条件 = main
        #        adoption 收到改写字节，允许 HEAD blob 与首次落地不同，见该函数 docstring）。
        #        `attested` 是整跑结论，一次放行覆盖本次**全部**
        #        违规；没有这一条，另有一张在场收据制造 stale 时，删掉/藏掉自己落过的收据
        #        （乃至已提交的 FAIL 收据）就能把 6/7 洗成 7/7。它同时承担 key 检查：删除后
        #        `rev-parse HEAD:<path>` 失败即 False（原 `landed - set(receipts)` 子集判据因此
        #        冗余，已删）。
        #      · 路径历史：每张落过的收据路径在 `base..HEAD` 内未被本分支的 D 或 M 触碰
        #        （`_receipt_path_was_touched`：第一父交付线 + 分支侧历史两路取并；改名按
        #        `--no-renames` 拆成 D+A，由 D 覆盖，`R` 在该口径下不产出；`_in_range_receipt_landings`
        #        走 `--diff-filter=A`，改名的新路径作为 `A` 收下，不受影响）。它挡的正是内容项
        #        挡不住的那一格：「改坏 / 删掉之后再写回原字节」——blob 会比回相等，中间那几笔
        #        被动过的提交只有路径历史看得见。
        #        r5 变异口径：内容项承担两条侧分支形状的判红（侧分支落收据 / 落 FAIL 收据后被
        #        merge 丢弃：`HEAD:path` 缺失 ⇒ False，路径项看不到从未进交付树的收据），删它
        #        （M9）恰命中这两条钉（`..._side_branch_fail_receipt_is_discarded` /
        #        `..._side_branch_receipt_is_discarded`）。r4 记的「M9 = 0」只说明当时没有测试
        #        覆盖它的贡献，不说明它不承重。
        #        路径项承重面最宽（r7 M10 ⇒ 10 条）：恢复原字节 ×2、侧分支普通提交改坏 / 删除 /
        #        改回被丢弃 ×3、侧分支 **merge 提交**里改坏 / 删除 / 写 FAIL ×3、两路的读失败钉
        #        各一。r6 变异口径：把侧查询的 `--diff-merges=first-parent` 换回 `--no-merges`
        #        （M20）⇒ 3 条嵌套侧 merge 钉转红（r5 时代这一维 M20 = 0，完全裸奔）。
        #        跳过步（r9 起）= 两个条件的**合取**，缺一不可：
        #          ① 命中提交在该路径的 blob ∈ `origin/main` **第一父线上**出版过的字节
        #             （`git log --first-parent --full-history --format=%H origin/main -- <path>`
        #             逐笔 `rev-parse`；被 main merge 进来又丢弃的侧支提交**不算**出版——r10
        #             Spec P1 的 k1/k4 两格）；
        #          ② 该字节由**一个「main 侧的父」逐字交给它**（donor 身份，链式 + memo）。
        #        r8 时代只有 ① 而**没有** ② ⇒ 分支自己用普通提交写出 main 曾出版、现已替换的
        #        字节会被放行（r9 Spec P1 的两条洗白格）。r9 补 ②、r10 给 ① 加 `--first-parent`。
        #        r6 起的 `current_main_blob` 例外已由 #1743（2026-12-23 裁决选项 A）删除：侧路
        #        与第一父交付线同口径，普通提交拷走 main 当前字节也判动过（单调判红）。
        #        删掉整步（M22，#1743 本树实测 5 钉）⇒ 3 条 adopt 钉 + P2 单调性钉 + 深度上限
        #        钉转红。把集合换回「该提交的第二父」（M27，实测 3 钉）⇒ 打掉 k1/k4 与交付线
        #        丢弃 topic 同类钉。删掉 donor 判定（M29，实测 7 钉）⇒ 2 条 P1 洗白格钉 + 2 条
        #        #1743 回归钉 + 交付线普通提交改写 main 钉 + 伪造时间钉 + 深度上限钉。
        #        候选集合枚举去掉 `--first-parent`
        #        （M32，实测 3 钉）⇒ k1/k4 与交付线丢弃 topic 同类钉；
        #        **同时**去掉两条 flag（M33，实测 1 钉）⇒ P2 单调性钉。单删 `--full-history`（M30）
        #        ⇒ **0 failed**（r10 实测，如实登记）。k1/k4 由 `--first-parent` 独承；P2
        #        单调性钉由两条 flag 的析取保护。两条读失败路径（`log` / 单笔 `rev-parse`）
        #        都 fail-closed。
        #        内容项一旦在位，就必须带 `-m`：否则 merge 落地的形状会被它误判成「落地后被动过」
        #        （M11 只改回默认 `False` ⇒ merge 钉转红）。
        first_receipt = False
        second_receipt = False
        if receipts_scanned:
            try:
                landed = _in_range_receipt_landings(repo_root, base, head_sha)
            except OSError:
                landed = None  # 落地历史读不出来 ⇒ 两支都判不了 ⇒ fail-closed
            if landed is not None:
                first_receipt = not in_range_receipts and not landed
                # `bool(landed)` 已删（防御性冗余：`in_range_receipts` 非空已蕴含区间内有落地）。
                second_receipt = (
                    bool(in_range_receipts) and bool(stale_ledger_violations)
                    and all(_receipt_matches_first_landing(repo_root, t, include_merges=True)
                            for t in landed)
                    and not any(_receipt_path_was_touched(repo_root, base, head_sha, t)
                                for t in landed)
                )
        if head_tree_proc.returncode == 0 and head_tree and (
            per_commit_transfer or first_receipt or second_receipt
        ):
            # #1663 R2 P4：这两句只说**判据**，不替落盘结果打包票——读数在 `main()` 里落盘，
            # 工作树与 HEAD 偏离时会被拒（`worktree_divergence`），`--since/--only/--affected`
            # 与 CI 则根本不落盘。写成"若落盘成功才…"，避免读者把横幅当既成事实。
            if first_receipt and not per_commit_transfer:
                detail.append("处置：本次完整 Gate-0 若把读数落盘成功（工作树与 HEAD 一致），"
                              "将复核当前 HEAD 并记录本分支第一张 PASS 收据"
                              "（区间内此前从未落过收据）")
            # `first_receipt`（区间内无收据）与 `second_receipt`（区间内有收据）互斥。
            elif second_receipt and not per_commit_transfer:
                detail.append("处置：本次完整 Gate-0 若把读数落盘成功（工作树与 HEAD 一致），"
                              "将复核当前 HEAD 并记录绑定当前台账指纹的 PASS 收据，"
                              "刷新区间内因台账漂移而 stale 的旧收据")
            else:
                detail.append("处置：本次完整 Gate-0 若把读数落盘成功（工作树与 HEAD 一致），"
                              "将复核当前 HEAD 并记录绑定该树与台账的新收据")
            return ReceiptCheckResult(True, "\n".join(detail), warn_only, "attested")
    if violations and _allow_current_full_run_receipt and not receipts_scanned:
        detail.append("收据扫描失败（读不全 HEAD 树里的收据）⇒ 状态未知，"
                      "不允许自举（首张 / 台账漂移刷新）")
    if violations and not warn_only:
        detail.append("处置：按 SDD §8.1 落盘 docs/gate/<被测树 sha>.json，或从第一父提交传递"
                      "读数（仅限 docs-only 改动），或在分支冻结 tip 上跑一次全量（其后仅 docs / 收据提交）")
    return ReceiptCheckResult(
        not violations, "\n".join(detail), warn_only,
        "violations" if violations else "clear",
    )


def run_lane(lane: Lane) -> tuple[int, float, str]:
    started = time.time()
    try:
        proc = subprocess.run(
            lane.argv, cwd=lane.cwd, env=_git_env_clean(lane.env), capture_output=True,
            text=True, encoding="utf-8", errors="replace", timeout=LANE_TIMEOUT, check=False,
        )
        return proc.returncode, time.time() - started, (proc.stdout or "") + (proc.stderr or "")
    except subprocess.TimeoutExpired:
        return 124, time.time() - started, f"⚠ 超时：超过 {LANE_TIMEOUT:.0f}s 仍未返回"
    except OSError as exc:  # 解释器/可执行文件本身起不来
        return 127, time.time() - started, f"⚠ 无法执行：{exc}"


# --------------------------------------------------------------------------- #
# 环境失败签名（#609，协议 §8.6 机械化口径）
# --------------------------------------------------------------------------- #
#: V1 只收**已有留档证据**的两条同一事件形态（#338 轮 7 孵化风暴，tracker 2026-10-03
#: 节：0xC0000142 ×133，沙箱孵化 / git 外调 / gate0 探针 / instance_lock 全同因；同窗
#: 并发全量、同树 6 轮全绿 ⇒ 结构上无法归因代码）。**新签名须另走新票**——窄进纪律
#: 同 §8.6 已知 flake 表：签名必须机械可复核，防「把真失败洗成环境项」的通道扩张。
#: 方案依据（协议 §1.3 三源）：pytest exit-codes（runner 内部错误 ≠ 测试失败，分立
#: 信号）、Buildbot EXCEPTION（infra 自身失败独立成态、绝不洗绿）、MS WinError.h
#: ERROR_DLL_INIT_FAILED=1114(0x45A) + NTSTATUS STATUS_DLL_INIT_FAILED=0xC0000142
#: （本地实测 3221225794 == 0xC0000142）。
ENV_SIGNATURES: tuple[dict, ...] = (
    {
        "id": "exit-0xc0000142",
        "rc": 3221225794,  # NTSTATUS STATUS_DLL_INIT_FAILED 作为进程退出码
        "output_contains": None,  # rc 本身即签名（风暴期实测留档形态）
        "evidence": "STATUS_DLL_INIT_FAILED (0xC0000142)：DLL 初始化失败——"
                    "进程孵化风暴形态（#338 轮 7 ×133 留档）",
    },
    {
        "id": "winerror-1114",
        "rc": 127,  # run_lane 的 OSError 兜底（解释器/可执行文件起不来）
        "output_contains": "WinError 1114",  # ERROR_DLL_INIT_FAILED
        "evidence": "WinError 1114 (ERROR_DLL_INIT_FAILED): A dynamic link library "
                    "(DLL) initialization routine failed.",
    },
)


def classify_env_failure(rc: int, output: str) -> dict | None:
    """对**失败**车道按环境项签名表分类；不命中返回 None。

    只认 **rc 形态锚定**：输出里出现签名字样但 rc 不在表内 ⇒ 不命中（普通断言红
    rc=1 可以原样引用环境签名文本——纯文本匹配放行就是洗绿通道）；rc=124（超时）
    另有语义不入本表；rc=0 不分类。命中返回签名条目（id + evidence），供读数与
    打印面取值。
    """
    if rc == 0:
        return None
    for sig in ENV_SIGNATURES:
        if rc != sig["rc"]:
            continue
        needle = sig["output_contains"]
        if needle is not None and needle not in (output or ""):
            continue
        return sig
    return None


def env_verdict_line(results: list[tuple[Lane, int, float, str]]) -> str | None:
    """§8.6 口径行（#609）：失败车道**全部**命中环境签名才返回，否则 None。

    归因 ≠ 通过：本行不改变判定/退出码（风暴期读数仍非绿证据，环境恢复后重跑取
    干净读数）；混合（env + 真红）不打——真红永远优先于归因。
    """
    failed = [(rc, out) for _lane, rc, _s, out in results if rc != 0]
    if not failed:
        return None
    sigs = [classify_env_failure(rc, out) for rc, out in failed]
    if any(sig is None for sig in sigs):
        return None
    ids = "、".join(sorted({sig["id"] for sig in sigs}))
    return (f"环境项之外 0 失败（{len(sigs)}/{len(sigs)} 命中签名 {ids}）⇒ 非代码归因，"
            "重跑取干净读数（判定仍 FAIL，不洗绿）")


def surface_report(since: str) -> str:
    """改动面（**信息展示**，不影响跑什么）。

    `--since` 缺省时退化为工作树未提交改动。此时车道 ①（diff-check）也**只覆盖工作树**，不检查「已提交但未推送」的提交。
    这是一个**降级**，不能靠读使用者自己想起来——所以写进返回值，而不只写在注释里。
    """
    if since:
        rng = _as_range(since)
        proc = git("diff", "--name-only", rng)
        scope = rng
    else:
        proc = git("status", "--porcelain")
        scope = "工作树（未提交）"
    # ⚠ **不许先 `strip()` 再切**：`git status --porcelain` 的前两列是状态码，第 3 列起才是路径，
    # 而 ` M x` 的**前导空格本身就是状态列的一部分**。先 strip 会吃一个字符——实测把
    # `scripts/…` 显示成 `cripts/…`（本车道 2026-09-22 自己打出来暴露的，见审计 §8.6）。
    lines = [ln for ln in proc.stdout.split("\n") if ln.strip()]
    files = [ln[3:].strip() for ln in lines] if not since else [ln.strip() for ln in lines]
    # 未给 --since 时只覆盖工作树（车道 ① 同理）⇒ 把降级写进返回值，别让人误读成「推送范围已查」。
    caveat = "" if since else ("；⚠ 未给 --since ⇒ 车道 ① 只覆盖工作树，不含已提交未推送的提交")
    if proc.returncode != 0:
        return f"改动面：?（{scope} 取不到）{caveat}"
    buckets: dict[str, int] = {}
    for path in files:
        top = path.split("/")[0]
        buckets[top] = buckets.get(top, 0) + 1
    if not buckets:
        return f"改动面：0 文件（{scope}）{caveat}"
    shown = "  ".join(f"{k} {v}" for k, v in sorted(buckets.items(), key=lambda kv: -kv[1]))
    return f"改动面：{len(files)} 文件（{scope}）— {shown}{caveat}"


# --------------------------------------------------------------------------- #
# 读数落盘与独立复核（issue #293）
# --------------------------------------------------------------------------- #

def _rel(path: str) -> str:
    """仓库相对路径（正斜杠）——打印与 JSON 里统一用这个形态。"""
    return os.path.relpath(path, REPO_ROOT).replace(os.sep, "/")


def _portable_argv(argv: list[str]) -> list[str]:
    """把 argv 里的**机器绝对路径**折成可携带形态。

    落盘文件进**版本控制**（而且是公开仓库），不应该把本机路径写进去：
    `REPO_ROOT` 前缀 ⇒ `.`；用户主目录前缀 ⇒ `~`；其余原样；分隔符统一正斜杠。
    `--replay` 用 `_expand_argv` 对称还原 —— 两边必须同时改，否则"原样重跑"就破了。
    """
    pairs = ((REPO_ROOT.replace("\\", "/"), "."), (os.path.expanduser("~").replace("\\", "/"), "~"))
    out: list[str] = []
    for el in argv:
        norm = el.replace("\\", "/")
        for prefix, mark in pairs:
            if norm == prefix:
                norm = mark
                break
            if norm.startswith(prefix + "/"):
                norm = mark + norm[len(prefix):]
                break
        out.append(norm)
    return out


def _expand_argv(argv: list[str]) -> list[str]:
    """`_portable_argv` 的逆（`--replay` 用）：`.` ⇒ `REPO_ROOT`，`~` ⇒ 用户主目录。"""
    out: list[str] = []
    for el in argv:
        if el == ".":
            out.append(REPO_ROOT)
        elif el.startswith("./"):
            out.append(os.path.join(REPO_ROOT, el[2:]))
        elif el == "~" or el.startswith("~/"):
            out.append(os.path.expanduser(el))
        else:
            out.append(el)
    return out


def _probe_version(argv: list[str] | None) -> str:
    """取某个工具自报的版本（取首行）。取不到就如实写 `unknown（…）`，**不编**。"""
    if not argv:
        return "missing"
    try:
        proc = subprocess.run(argv, cwd=REPO_ROOT, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=20, check=False)
    except subprocess.TimeoutExpired:
        return "unknown（超时）"
    except OSError as exc:
        return f"unknown（{type(exc).__name__}）"
    text = ((proc.stdout or "") + (proc.stderr or "")).strip()
    first = text.split("\n")[0].strip() if text else ""
    if proc.returncode != 0 or not first:
        return "unknown（取不到）"
    return first


def tool_versions() -> dict[str, str]:
    """本次读数涉及的工具版本（票面 #293 明列的字段之一）。缺失一律写 `missing`。"""
    out: dict[str, str] = {"git": _probe_version(["git", "--version"])}
    py = venv_python()
    out["python"] = _probe_version([py, "--version"]) if py else "missing"
    ruff = venv_exe("ruff")
    out["ruff"] = _probe_version([ruff, "--version"]) if ruff else "missing"
    node = shutil.which("node")
    out["node"] = _probe_version([node, "--version"]) if node else "missing"
    # 前端两条走包的 .js 入口（与车道 ③④ 同一形态），不经过 npm / .bin/*.cmd。
    for name, rel in (("oxlint", os.path.join("node_modules", "oxlint", "bin", "oxlint")),
                      ("tsc", os.path.join("node_modules", "typescript", "bin", "tsc"))):
        js = os.path.join(WEB_DIR, rel)
        out[name] = _probe_version([node, js, "--version"]) if (node and os.path.isfile(js)) else "missing"
    return out


def _env_overrides(lane: Lane) -> dict[str, str]:
    """车道显式设过的环境变量（**只记与当前进程不同的键**）。

    复核时必须原样重放：`pytest` 那两条车道设了 `PYTHONUTF8=1` / `PYTHONPATH=`，
    不重放就会拿到不同的读数 —— "同一命令"包括它的环境。
    """
    if not lane.env:
        return {}
    return {k: v for k, v in lane.env.items() if os.environ.get(k) != v}


def reading_doc(*, head: str, tree: str, argv: list[str], wall: float,
                results: list[tuple[Lane, int, float, str]],
                affected: dict | None, changed: list[str],
                worktree: dict | None = None,
                review_ledger: dict | None = None) -> dict:
    """拼出落盘的读数文档。

    **票面 #293 的字段要求**（`sha` + `^{tree}` + 每车道结论 + 墙钟 + 工具版本）由
    `sha` / `tree` / `lanes[].status` / `wall_seconds` / `tool_versions` 承载；
    `argv` + `cwd` + `env` 让 `--replay` 能**原样重跑**，否则"可独立复核"就只剩人眼比对。
    失败车道的输出尾部一并落下（红在哪要能直接看见）；通过车道不记输出（免得 JSON 变成日志）。
    """
    lanes: list[dict] = []
    for lane, rc, secs, out in results:
        entry: dict = {
            "name": lane.name,
            "desc": lane.desc,
            "status": "PASS" if rc == 0 else "FAIL",
            "rc": rc,
            "seconds": round(secs, 2),
            "cwd": _rel(lane.cwd),
        }
        if lane.argv is None:
            entry["argv"] = None
            entry["command"] = None
            entry["blocked"] = lane.blocked
        else:
            portable = _portable_argv(lane.argv)
            entry["argv"] = portable
            entry["command"] = " ".join(portable)
            overrides = _env_overrides(lane)
            if overrides:
                entry["env"] = overrides
        if rc != 0:
            tail = [ln for ln in out.split("\n") if ln.strip()][-8:]
            if tail:
                entry["output_tail"] = tail
            # #609：环境项归因（additive；status / result / 退出码全不变，不洗绿）。
            sig = classify_env_failure(rc, out)
            if sig is not None:
                entry["env_signature"] = {"id": sig["id"], "evidence": sig["evidence"][:200]}
        lanes.append(entry)
    failed = [e["name"] for e in lanes if e["status"] != "PASS"]
    # §8.6 结构化环境项（#609）：恒在（干净运行 = 空列表）；命中签名的车道逐条记。
    env_failures = [
        {"lane": e["name"], "rc": e["rc"],
         "signature": e["env_signature"]["id"], "evidence": e["env_signature"]["evidence"]}
        for e in lanes if "env_signature" in e
    ]
    doc = {
        "schema": 1,
        "gate": "gate0",
        "recorded_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "sha": head,
        "tree": tree,
        "argv": list(argv),
        "result": "FAIL" if failed else "PASS",
        "passed": len(lanes) - len(failed),
        "total": len(lanes),
        "failed": failed,
        # #609（§8.6）：环境项结构化字段——additive、不 bump schema（消费面已核：
        # CI gate0.yml 只消费退出码；--replay 只比车道名集合 + 每车道 status）。
        "env_failures": env_failures,
        "wall_seconds": round(wall, 2),
        "budget_seconds": GATE0_BUDGET,
        "lane_timeout_seconds": LANE_TIMEOUT,
        "tool_versions": tool_versions(),
        "scope": {
            "covers": "gate0.py 的机械车道（见 lanes）",
            "does_not_cover": [
                "AGENTS.md §14.10 的集成前**完整**门禁重车道：pytest-full / pytest-clean / vitest / build / e2e / live",
                "两轴独立审查与 Runtime Verification 的人工判据",
            ],
        },
        "affected": (dict(affected, changed_files=len(changed)) if affected is not None else None),
        # 读数**自证**它跑在哪棵树上：落盘前已断言追踪文件与 HEAD 一致、且无 assume-unchanged /
        # skip-worktree 位（否则根本走不到这里）。未跟踪文件里**不适配车道输入**的那些如实列出，
        # 免得读者以为「工作树完全等于 HEAD」（那是更强的、我们**没有**证明的断言）。
        "worktree": {
            "tracked_matches_head": True,
            "untracked": [ln[3:].strip() for ln in (worktree or {}).get("untracked", [])][:20],
            "untracked_total": len((worktree or {}).get("untracked", [])),
        },
        "lanes": lanes,
    }
    if review_ledger is not None:
        doc["review_ledger"] = review_ledger
    return doc


#: 未被跟踪、但**可能被某条车道读进来**的后缀 ⇒ 出现就拒绝落盘（fail-closed）。
#: ruff 读 py/pyi/ipynb；oxlint / tsc 读 ts/tsx/js/jsx/mjs/cjs/vue；stylelint 读 css；
#: guards / coverage 读 tsv（映射表、台账）与 json/toml/cfg/ini/yaml 一类配置。
LANE_INPUT_SUFFIXES = (
    ".py", ".pyi", ".ipynb",
    ".ts", ".tsx", ".mts", ".cts", ".js", ".jsx", ".mjs", ".cjs", ".vue",
    ".css",
    ".json", ".toml", ".cfg", ".ini", ".tsv", ".yaml", ".yml",
)

#: 本脚本**自己的输出**目录：它不是任何车道的输入（没有车道读 `docs/gate/**`），而落盘必然把它
#: 造出来 ⇒ 必须从「车道输入」判据里排除，否则「同一棵树重跑」永远走不到（第二次一定被守卫拒）。
GATE_DIR_PREFIX = GATE_DIR.replace(os.sep, "/") + "/"


def worktree_divergence() -> dict:
    """工作树对 `HEAD` 的偏离（**不依赖本地 config，也不盲信 `git status`**）。

    车道是在**工作树**上跑的，而读数只能记 `HEAD` 的 `sha` / `^{tree}` ⇒ 两者一旦不一致，
    写出去的读数就指到了一棵**没被测过的树**（协议 §8.7 第 3 条）。返回四类：

      · `tracked`   —— 追踪文件的内容/类型偏离。**显式**带 `--untracked-files=all`：
                        `git config status.showUntrackedFiles no` 挡不住它（R1 实测过这个绕过）。
      · `hidden`    —— `assume-unchanged` / `skip-worktree` 位。⚠ 这两个位让 `git status`
                        **彻底看不见**该文件的改动（R1 实测：打上 assume-unchanged 后改文件，
                        `git status --porcelain` 仍为空、落盘照样成功）⇒ 必须单独查 `ls-files -v`。
      · `untracked` —— 其余未跟踪文件（**如实记录，不据以拒绝**）。
      · `risky`     —— 未跟踪文件里**后缀命中 `LANE_INPUT_SUFFIXES`** 的那些（据以拒绝）。

    `tracked` / `hidden` / `risky` 非空 ⇒ 拒绝落盘并 FAIL。**不**把「有任何未跟踪文件」当拒绝
    理由（本仓稳态就有 `?? .zcodeignore`）—— 那会把「读数的唯一来源」永久卡死；也不把
    `docs/gate/` 自己的产物算成「车道输入」（它不是任何车道的输入，见 `GATE_DIR_PREFIX`）。

    ⚠ `git status` 天生遵守 `.git/info/exclude`，且**没有任何 config 能关掉它**：攻击者把
    未跟踪的车道语义文件（`conftest.py` / `ruff.toml` / `tsconfig*.json` / `*.d.ts` …）追加进
    `.git/info/exclude` 后，status 完全看不见 ⇒ 车道在 ≠HEAD 的被污染工作树上跑而守卫不拦
    （2026-09-23 严格审查实测复现，P1-c 同族姐妹面）。⇒ 未跟踪集合不只看 status，还要并上
    `git ls-files --others --exclude-per-directory=.gitignore`——只应用**已入库**的 `.gitignore`
    （改它本身会被 ① 追踪偏离抓住），**绕开** `info/exclude` 与 `core.excludesFile` 这两个本地
    藏匿面；不能裸 `--others`（本仓实测会多出 5.5 万条 node_modules 噪音灌进读数）。方向
    fail-closed（本地藏不住、噪音不暴涨）；`risky` 只按 `LANE_INPUT_SUFFIXES` 过滤。
    """
    def probe(*args: str) -> str:
        result = git(*args)
        if result.returncode != 0:
            raise RuntimeError("cannot verify worktree divergence")
        return result.stdout

    tracked: list[str] = []
    untracked: list[str] = []
    # `-c core.quotepath=false`：让 `git status` 以**原始字节**输出非 ASCII 路径，而不是 C-quote
    # （`?? "ZZ_\344\270\255..."`）。否则 `endswith(LANE_INPUT_SUFFIXES)` 对带引号/八进制转义的
    # 路径恒为假 ⇒ 非 ASCII 的未跟踪车道输入被守卫**放行**（R2 P1-b 实测复现）。
    stat = probe("-c", "core.quotepath=false", "status", "--porcelain", "--untracked-files=all")
    for line in stat.splitlines():
        if not line.strip():
            continue
        (untracked if line.startswith("??") else tracked).append(line)
    # info/exclude 盲区兜底（见 docstring ⚠ 段）：`ls-files --others --exclude-per-directory=
    # .gitignore` 只应用已入库的 .gitignore、绕开本地藏匿面，把 status 看不见的未跟踪文件并入
    # 同一判据。同样带 `-c core.quotepath=false`（P1-b 同族：`ls-files` 对非 ASCII 路径默认
    # 也 C-quote）。去重键与下方 `risky` 过滤的切片口径一致。
    seen = {u[3:].strip() for u in untracked}
    for p in probe("-c", "core.quotepath=false", "ls-files", "--others",
                    "--exclude-per-directory=.gitignore").splitlines():
        if p and p not in seen:
            untracked.append("?? " + p)
    # 除 `H`（正常缓存）以外的任何位都算偏离：`S` = skip-worktree、小写 = assume-unchanged。
    hidden = [ln for ln in probe("ls-files", "-v").splitlines() if ln[:1] and ln[:1] != "H"]
    risky = [
        u for u in untracked
        if u[3:].strip().lower().endswith(LANE_INPUT_SUFFIXES)
        and not u[3:].strip().replace(os.sep, "/").startswith(GATE_DIR_PREFIX)
    ]
    return {"tracked": tracked, "hidden": hidden, "untracked": untracked, "risky": risky}


def write_reading(*, head: str, tree: str, argv: list[str], wall: float,
                  results: list[tuple[Lane, int, float, str]],
                  affected: dict | None, changed: list[str],
                  worktree: dict | None = None) -> str:
    """落盘到 `docs/gate/<head sha>.json`，返回绝对路径。

    文件名用**全 40 位 sha**：短 sha 的宽度是环境属性（同一提交 7 位 / 8 位都实测过），当键会撞。
    键是 `sha` 而**不是** `^{tree}`：共享同一棵树的多个提交（纯 docs 提交）各自产出一份，
    `--replay` 各认各的。**同一个 sha 重跑会覆写同名文件**（读数以最后一次为准）—— 有意的。
    ⚠ 但「重跑」有个前置：落盘一定把 `docs/gate/<sha>.json` 造出来，**只要它还没被提交**，守卫就
    放行（它被 `GATE_DIR_PREFIX` 排除在「车道输入」之外）；**一旦它进了某个提交**，再跑就是
    「追踪文件被改写」⇒ 守卫拒绝。想在那个 sha 上再取一次读数：要么先把这份读数提交掉、再在别处
    checkout 该 sha 跑，要么本次只是「看一眼」就加 `--no-record`。
    ⇒ 这段是本机制**固有的自指**（树里的文件无法认证它自己），如实写在这里，别读成 bug。
    """
    review_ledger = _review_ledger_receipt(REPO_ROOT, head, results)
    doc = reading_doc(head=head, tree=tree, argv=argv, wall=wall, results=results,
                      affected=affected, changed=changed, worktree=worktree,
                      review_ledger=review_ledger)
    if doc["result"] == "PASS" and review_ledger["coverage"] is None:
        raise ValueError("coverage lane output cannot be recorded in review_ledger receipt")
    out_dir = os.path.join(REPO_ROOT, GATE_DIR)
    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, f"{head}.json")
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        json.dump(doc, fh, ensure_ascii=False, indent=2)
        fh.write("\n")
    return path


def replay_reading(path: str) -> int:
    """独立复核（票面 #293 的 AC）：按落盘里的 `argv` / `cwd` / `env` **原样重跑**，比对判定。

    比的是**判定**（每条车道的 PASS/FAIL），**不是墙钟** —— 票面明写"墙钟允许不同"。

    **它证明什么、不证明什么**（R1 findings 后收紧，2026-09-22）：
    · 证明："落盘里这些命令，在**当前工作树**上也给出同样的判定"。
    · **不**证明"落盘那棵树被复核了" —— 落盘文件必然落在其目标 sha 的**子提交**里，所以复核时的
      `HEAD` 天然不等于落盘 sha。两者不同时**打印出来**，别读成同一棵。
    · 因此还做四道机械校验，任一不过一律 FAIL（缺一即不可引用）：
      ① 落盘 `sha` / `tree` 必须是 40 位 hex；且 `sha` 在本仓**真实存在**、它的 `^{tree}` 必须
         **等于**落盘写的 `tree`（伪造的 sha、或 sha 与 tree 不自洽 ⇒ 直接拒；`deadbeef…` 这类
         在 R1 里被实测过能骗过旧版复核）；
      ② 落盘里的**车道名集合**必须与当前脚本的车道集合完全一致 —— 脚本演化后旧 JSON 不得静默
         "复核通过"而新车道从未被跑；
      ③ 有车道 `argv` 缺失（工具缺失/被拦）⇒ **FAIL，不是 SKIP**（"核对不了就不放行"）；
      ④ 当前工作树不得偏离 `HEAD`（同 `worktree_divergence()`），否则"判定相同"毫无意义。
    """
    try:
        with open(path, encoding="utf-8") as fh:
            doc = json.load(fh)
    except (OSError, ValueError) as exc:
        print(f"❌ 读不到 / 解析不了读数：{exc}")
        return 1
    lanes = doc.get("lanes") or []
    if not lanes:
        print("❌ 读数里没有 lanes")
        return 1
    recorded_sha = str(doc.get("sha") or "")
    recorded_tree = str(doc.get("tree") or "")
    if not re.fullmatch(r"[0-9a-f]{40}", recorded_sha) or not re.fullmatch(r"[0-9a-f]{40}", recorded_tree):
        print(f"❌ 落盘里的 sha / tree 不是 40 位 hex：sha={recorded_sha!r} tree={recorded_tree!r}")
        return 1
    real_tree = git("rev-parse", "--verify", "--quiet", recorded_sha + "^{tree}").stdout.strip()
    if real_tree != recorded_tree:
        print(f"❌ 落盘署名不自洽：sha={recorded_sha[:12]} 在本仓解析出的 tree="
              f"{real_tree[:12] or '（该 sha 不存在）'}，而落盘写的是 {recorded_tree[:12]}"
              " ⇒ 这份读数不可引用（篡改过 / 不是本仓的读数）。")
        return 1
    divergence = worktree_divergence()
    blocking = divergence["tracked"] + divergence["hidden"] + divergence["risky"]
    if blocking:
        print(f"❌ 复核前工作树已偏离 HEAD（{len(blocking)} 条）⇒ “判定相同”证明不了任何东西。"
              " 先提交/摘掉这些改动再来。")
        return 1
    current = [ln.name for ln in build_lanes("")]
    recorded_names = [ln.get("name") for ln in lanes]
    if recorded_names != current:
        print("❌ 车道集合不一致 —— 脚本已演化，这份落盘的复核结论**不成立**：")
        print(f"     落盘：{recorded_names}")
        print(f"     当前：{current}")
        return 1
    print(f"复核 {_rel(os.path.abspath(path))}：落盘 sha={recorded_sha[:12]} "
          f"tree={recorded_tree[:12]} 落盘判定={doc.get('result')}")
    head = git("rev-parse", "HEAD").stdout.strip()
    if head != recorded_sha:
        print(f"⚠ 当前 HEAD={head[:12]} ≠ 落盘 sha={recorded_sha[:12]}（落盘文件必然在其目标 sha 的"
              "子提交里）⇒ 本复核只证明「这些命令在当前工作树上也给出同样判定」，**不**等于复核了落盘那棵树。")
    print("─" * 72)
    bad: list[str] = []
    for lane in lanes:
        name = lane.get("name") or "?"
        recorded = lane.get("argv")
        if not recorded:
            bad.append(name)
            print(f"  {name:11s} FAIL  落盘里没有 argv（{lane.get('blocked') or '未记录原因'}）"
                  " ⇒ 复核不了就不放行")
            continue
        lane_argv = _expand_argv(recorded)
        env = _receipt_lane_env(lane.get("env"))
        cwd = os.path.join(REPO_ROOT, lane.get("cwd") or ".")
        try:
            proc = subprocess.run(lane_argv, cwd=cwd, env=env, capture_output=True, text=True,
                                  encoding="utf-8", errors="replace",
                                  timeout=LANE_TIMEOUT, check=False)
            rc = proc.returncode
        except subprocess.TimeoutExpired:
            rc = 124
        except OSError:
            rc = 127
        status = "PASS" if rc == 0 else "FAIL"
        same = status == lane.get("status")
        if not same:
            bad.append(name)
        verdict = "一致" if same else f"不一致（落盘是 {lane.get('status')}）"
        print(f"  {name:11s} {status:4s} {verdict}")
    print("─" * 72)
    if bad:
        print(f"❌ 复核不一致：{', '.join(bad)} —— 该落盘读数**不可引用**")
        return 1
    print("✅ 复核一致：落盘里每条车道重跑得到相同判定（墙钟不参与比对）。")
    return 0


def usage() -> int:
    print(__doc__.strip())
    return 0


def receipt_self_cover(record: bool, partial: bool, ci_env: str | None) -> bool:
    """#1602：本地**落盘型全量**跑允许 receipt-present 自举（self-cover）。

    背景（死锁实证，issue #1602）：硬口径下「冻结 tip 裸跑全量」自身会被 receipt-present
    判红（6/7）⇒ 只能落无效 FAIL 收据 ⇒ 第一张 PASS 收据永远无法出生。而违规集合按构造
    ⊆ `merge-base..HEAD`，全是 HEAD 的祖先、尾判 `HEAD..HEAD` 为空 ⇒ **本次跑即将落盘的
    PASS 收据（键=HEAD）恰覆盖全部违规**（形状④）。因此在满足全部条件时不把 guards 车道
    改写为失败，收据按真实车道读数落 PASS； enforcement 移交 CI：

    · `record`（`--no-record` 不落盘 ⇒ 不能自举——没有收据会落地）；
    · 非 `partial`（`--since/--only/--affected` 是局部跑、不落盘 ⇒ 同上）；
    · 非 CI（GitHub Actions 恒设 `CI=true`）：CI 侧仍按已提交收据硬口径执法——本地忘了
      把收据随代码提交 ⇒ CI 的 receipt-present 照红。威胁模型是防手滑不是防对抗（同
      gate0.yml 头注），环境变量这层判定与全仓既有口径一致。
    """
    return record and not partial and not ci_env


def _receipt_fold_cause(check: ReceiptCheckResult) -> str:
    """折叠时更正行括号里的原因（#1744）：只读 `check.detail`，不改判定。"""
    lines = check.detail.splitlines()
    missing = sum(1 for line in lines if line.startswith("missing receipt for "))
    m = re.search(r"违规 (\d+) 笔", lines[0] if lines else "")
    total = int(m.group(1)) if m else None
    if total is not None and missing == total:
        return f"{total} 笔 missing receipt"
    if total is not None and missing:
        return f"{total} 笔违规（其中 missing receipt {missing} 笔）"
    if total is not None:
        return f"{total} 笔违规"
    return "收据检查未通过"


def _apply_receipt_check(results: list[tuple[Lane, int, float, str]],
                         *, will_record_receipt: bool = False) -> str | None:
    """receipt-present（#1338 改动 3）：折进 guards 车道判定，**不新增车道**（仍是 7 条）。

    只在 guards 本身全绿时跑；收据缺失且不在首周 warn-only 内 ⇒ 把该车道改写成失败。
    一次完整、全绿且确实会落盘（`will_record_receipt`）的运行可自举当前 HEAD 的收据（首张或
    台账漂移后的刷新）；落盘本身发生在 `main()`，脏工作树会被拒 ⇒ 横幅只描述判据，不宣称收据
    已落地（#1663 R2 P4）。
    就地改写 `results`（与原来 main() 里的内联逻辑逐行等价）。**折叠发生时返回一行更正文本**
    （`[idx/N] guards PASS → FAIL（receipt-present 折叠：…）`，#1744），由 `main()` 紧接进度行
    块打印——进度行保留车道自身结论，页脚按折叠后结果，两侧不再静默翻转；未折叠时返回 None。

    例外（#1602/#1555）：`will_record_receipt=True` 且本次为全绿全量跑时，走
    `receipt_present_check(_allow_current_full_run_receipt=True)` 的 attested 路径——
    本次跑落盘的 PASS 收据（键=HEAD）绑定该树与台账指纹后覆盖全部违规；CI 侧
    `will_record_receipt=False`，仍按已提交收据硬口径执法。attested 的三种来源（逐笔传递 /
    首张收据 #1663 / 第二代台账漂移刷新 #1692）都在被调函数里判定，这里不再重复。
    """
    for i, (lane, rc, secs, out) in enumerate(results):
        if lane.name == "guards":
            if rc == 0:
                full_run = (
                    will_record_receipt
                    and [other.name for other, _rc, _s, _o in results]
                    == [lane.name for lane in build_lanes("")]
                )
                full_pass = full_run and all(
                    other_rc == 0 for _other, other_rc, _s, _o in results
                )
                coverage_only_failure = full_run and {
                    other.name for other, other_rc, _s, _o in results if other_rc != 0
                } == {"coverage"}
                check = receipt_present_check(
                    _allow_current_full_run_receipt=full_pass,
                )
                if not check.ok:
                    if check.warn_only:
                        print("warn-only receipt-present (#1338 change 3, first week): alert only, not counted")
                        print(check.detail)
                    elif coverage_only_failure and check.status == "violations":
                        print("⚠ receipt-present deferred until coverage is green; this run cannot issue a PASS receipt")
                        print(check.detail)
                    else:
                        results[i] = (lane, 1, secs, out + "\n" + check.detail)
                        return (f"[{i + 1}/{len(results)}] guards PASS → FAIL（receipt-present 折叠："
                                f"{_receipt_fold_cause(check)}）")
                elif full_pass and check.status == "attested":
                    print("self-cover receipt-present (#1602 attested, #1555 bound): 本次本地全量跑"
                          "落盘的 PASS 收据（键=HEAD，绑定该树与台账指纹）覆盖以上全部违规"
                          " ⇒ 不改写 guards 车道。")
                    # #1663 R2 P4：只声明"本跑会核对 HEAD，收据落点是 docs/gate/<tip>.json"，
                    # 不预先宣称已落盘/一定会落盘（落盘在 main() 里，脏工作树会被拒）。
                    print("⚠ receipt-present: this successful full run checks HEAD and targets a fresh"
                          " HEAD receipt at docs/gate/<this tip>.json (written only if the reading"
                          " lands: clean worktree, no --since/--only/--affected, not CI)")
                    print(check.detail)
                    print("⚠ 该收据文件（docs/gate/<本 tip>.json）必须随代码一起提交；"
                          "漏提交时 CI 侧 receipt-present 仍按硬口径红。")
            break


def main(argv: list[str]) -> int:
    _utf8_stdio()
    since, only, affected_rev, replay_path = "", "", "", ""
    record = True
    rest = list(argv)
    while rest:
        arg = rest.pop(0)
        if arg == "--since":
            since = rest.pop(0) if rest else ""
        elif arg == "--affected":
            affected_rev = rest.pop(0) if rest else ""
        elif arg == "--only":
            only = rest.pop(0) if rest else ""
        elif arg in ("-h", "--help"):
            return usage()
        elif arg == "--list":
            for lane in build_lanes(""):
                print(f"  {lane.name:11s} {lane.desc}")
            return 0
        elif arg == "--replay":
            replay_path = rest.pop(0) if rest else ""
        elif arg == "--no-record":
            record = False
        else:
            print(f"未知参数：{arg}\n")
            return usage() or 1

    if replay_path:
        return replay_reading(replay_path)

    if affected_rev:
        # 车道①（diff-check）与改动面报告都用同一区间，避免"受影响集合用 A、空白检查用 B"两套口径。
        # ⚠ 同时给了 `--since` 时也必须**统一到 `--affected` 的范围**：此前写成
        # `if affected_rev and not since:`，实测同一份输出里会同时出现 `受影响面（--affected A）`
        # 与 `改动面：…（B）` 两个范围（2026-09-22 审查实测）—— 正是本处要消灭的那种分裂。
        if since and _as_range(since) != _as_range(affected_rev):
            print(f"⚠ --since（{_as_range(since)}）与 --affected（{_as_range(affected_rev)}）范围不同："
                  "一律以 --affected 的范围为准（否则空白检查与受影响集合会变成两套口径）。")
        since = affected_rev

    lanes = build_lanes(since)

    # `--affected`：按机械映射把车道收敛到受影响集合。**默认路径完全不受影响**（不带该参数即全量）。
    affected: dict | None = None
    changed: list[str] = []
    if affected_rev:
        try:
            rows = parse_map()
        except (OSError, ValueError) as exc:
            print(f"❌ 读不到 / 解析不了 {MAP_PATH}：{exc}")
            return 1
        got = changed_files(affected_rev)
        if got is None:
            print(f"❌ 取不到改动面：git diff --name-only {affected_rev}..HEAD 失败")
            return 1
        changed = got
        affected = affected_summary(rows, changed)
        # 空改动面 ⇒ **fail-closed，不收敛**：否则 `--affected <刚提交的 sha>`（此时
        # `git diff --name-only <sha>..HEAD` 恰为空）会打印出 `Gate-0 PASS：0/0 通过` ——
        # 一个与真 PASS **不可区分**的绿（2026-09-22 审查实测）。那不是"没有受影响面"，
        # 是"这个范围里根本没有改动"，属于用错参数，必须响亮退回全量。
        if not affected["unmapped"] and changed:
            keep = set(affected["lanes"])
            lanes = [ln for ln in lanes if ln.name in keep]
        # else：fail-closed —— 有路径映射不到就**不动车道集合**（= 保持全量），只再加 focused。
        # 反过来写（if unmapped: pass / else: 收敛）是等价但更难读的写法，一次就够。
        focused_todo, manual_focused = focused_lanes(affected["focused"])
        lanes = lanes + focused_todo

    if only:
        lanes = [ln for ln in lanes if ln.name == only]
        if not lanes:
            print(f"未知车道：{only}")
            return 1

    head = git("rev-parse", "HEAD").stdout.strip()
    tree = git("rev-parse", "HEAD^{tree}").stdout.strip()
    print(f"Gate-0（推送前快速门禁）  tip={head[:12]}  tree={tree[:12]}  预算目标={GATE0_BUDGET:.0f}s")
    # 协议要求任何门禁读数都必须能指到"跑在哪棵树上（sha + ^{tree}）"，所以上面两行都在。
    print("─" * 72)

    if affected is not None:
        print(f"受影响面（--affected {affected_rev}）：改动 {len(changed)} 文件 → 命中 {len(affected['layers'])} 层")
        print(f"  · 受影响车道：{', '.join(affected['lanes']) or '（无）'}")
        inline_focused = [t for t in affected["focused"] if focused_runner(t) == "pytest"]
        print(f"  · 受影响 focused（本脚本内联跑 pytest 子集）：{', '.join(inline_focused) or '（无）'}")
        if manual_focused:
            print("  · ⚠ 受影响 focused **本脚本不内联**，需按 §2 命令人工跑（原因随项注明）：")
            for item in manual_focused:
                print(f"       - {item}")
        heavy = [x for x in affected["lanes"] if x in HEAVY_LANE_IDS]
        if heavy:
            print(f"  · ⚠ 受影响但**本脚本不跑**的重车道：{', '.join(heavy)}"
                  "（按 docs/agents/verification.md §2 的命令跑）")
        if affected["unproven"]:
            print(f"  · ⚠ unproven（blast-radius 阶梯 < 4：未跑真代码证明「其余车道不受影响」）："
                  f"{', '.join(affected['unproven'])}")
        if not changed:
            print("  · ⚠ 改动面为空（该范围没有任何改动文件）⇒ **fail-closed：跑全部车道**"
                  "（不收敛成 0 条 —— 否则会打印出与真 PASS 不可区分的「0/0 通过」）")
        if affected["unmapped"]:
            print(f"  · ❌ 未映射路径 {len(affected['unmapped'])} 个 ⇒ **fail-closed：跑全部车道**（请补 map）")
            for u in affected["unmapped"][:10]:
                print(f"       {u}")
        print("  · 边界：--affected 只用于**失败后的增量重跑**；不得替代推送前全量 Gate-0，"
              "也不得替代集成前完整门禁（协议 §8.8.4 第 1 行）。")
        print("─" * 72)

    results: list[tuple[Lane, int, float, str]] = []
    started = time.time()
    for idx, lane in enumerate(lanes, 1):
        if lane.argv is None:
            print(f"[{idx}/{len(lanes)}] {lane.name:11s} FAIL  工具缺失：{lane.blocked}")
            results.append((lane, 1, 0.0, f"工具缺失：{lane.blocked}"))
            continue
        rc, secs, out = run_lane(lane)
        print(f"[{idx}/{len(lanes)}] {lane.name:11s} {'PASS' if rc == 0 else 'FAIL'}  {secs:6.2f}s")
        results.append((lane, rc, secs, out))

    # CI 侧不自举（#1602 边界）：GitHub Actions 恒设 CI=true，receipt-present 按
    # 已提交收据硬口径执法；本地落盘型全量跑才允许 attested 自举。
    record_here = (
        record and not only and not affected_rev and not since
        and not os.environ.get("CI")
    )
    fold_note = _apply_receipt_check(results, will_record_receipt=record_here)
    if fold_note is not None:
        # #1744：进度行保留车道自身结论（上块已打 PASS），折叠发生时紧接进度行块补更正行，
        # 否则同一份输出里 guards 先 PASS 后 FAIL 静默翻转；页脚仍按折叠后 results。
        print(fold_note)

    wall = time.time() - started
    for lane, rc, _secs, out in results:
        if rc == 0:
            continue
        print("─" * 72)
        print(f"▼ {lane.name} 失败（{lane.desc}）——输出尾部 {TAIL_LINES} 行：")
        lines = [ln for ln in out.split("\n") if ln.strip()]
        for line in lines[-TAIL_LINES:]:
            print(f"  {line}")
        if not lines:
            print("  (无输出)")

    print("─" * 72)
    print(surface_report(since))
    # ── 读数落盘（issue #293）：门禁读数的**唯一来源** ─────────────────────────────
    # 只在**裸全量**运行时落盘：`--since` / `--only` / `--affected` 都是局部读数（推送范围 / 单车道 /
    # 受影响面），写进同一个 `<sha>.json` 会把该树的全量结论覆写掉。落盘前还要求工作树干净（见下）。
    if record and not record_here:
        print("读数：本次是局部运行（--since / --only / --affected）"
              "⇒ **不落盘**（那不是全量门禁读数，避免覆写该树的全量结论）")
    if record_here:
        divergence = worktree_divergence()
        blocking = divergence["tracked"] + divergence["hidden"] + divergence["risky"]
        if blocking:
            # fail-closed：车道跑在**工作树**上，读数却只能记 `HEAD` 的 `sha` / `^{tree}`。
            print("❌ 读数落盘被拒：工作树与 HEAD 的偏离会**影响车道输入** ⇒ 车道是在**工作树**上"
                  "跑的，而读数只能记 HEAD 的 `sha` + `^{tree}`；")
            print("   写出去就成了「指到一棵没被测过的树」的读数（协议 §8.7 第 3 条）。")
            for label, key in (("追踪文件偏离", "tracked"),
                               ("assume-unchanged / skip-worktree 位", "hidden"),
                               ("未跟踪的**车道输入**（后缀命中）", "risky")):
                items = divergence[key]
                if not items:
                    continue
                print(f"   · {label}：{len(items)} 条")
                for ln in items[:6]:
                    print(f"       {ln}")
                if len(items) > 6:
                    print(f"       …（共 {len(items)} 条）")
            if divergence["untracked"]:
                print(f"   （另有 {len(divergence['untracked'])} 个未跟踪文件，后缀不命中车道输入"
                      " ⇒ 不阻断；它们会如实记进读数的 `worktree.untracked`）")
            print("   处置：先把这些改动落成 commit（**不要** `git stash`；`assume-unchanged` 位用"
                  " `git update-index --no-assume-unchanged <path>` 摘掉）再重跑；"
                  "只想看一眼、不落盘就加 `--no-record`。")
            return 1
        try:
            path = write_reading(head=head, tree=tree, argv=list(argv), wall=wall,
                                 results=results, affected=affected, changed=changed,
                                 worktree=divergence)
            print(f"读数已落盘：{_rel(path)}")
        except (OSError, ValueError) as exc:
            # fail-closed：读数的唯一来源写不出来 ⇒ 这条"通过"不可引用（与"核对不了就不放行"同向）。
            print(f"❌ 读数落盘失败：{exc}")
            return 1
    if wall > GATE0_BUDGET:
        print(f"⚠ 超过预算目标：墙钟 {wall:.1f}s > {GATE0_BUDGET:.0f}s（预算只是目标，不改变上面的判定）")
    failed = [lane.name for lane, rc, _s, _o in results if rc != 0]
    if failed:
        print(f"Gate-0 FAIL：{len(results) - len(failed)}/{len(results)} 通过，墙钟 {wall:.1f}s")
        print(f"失败车道：{'、'.join(failed)}")
        # #609（§8.6）：失败车道**全部**命中环境签名才打口径行——归因展示，判定与
        # 退出码不变（混合不打，真红优先；详见 env_verdict_line docstring）。
        env_line = env_verdict_line(results)
        if env_line is not None:
            print(env_line)
        print(f"增量验证：修好后只重跑那一条即可，例如  python scripts/gate0.py --only {failed[0]}")
        return 1
    print(f"Gate-0 PASS：{len(results)}/{len(results)} 通过，墙钟 {wall:.1f}s")
    print("提醒：Gate-0 只覆盖机械可判项；集成前仍须跑完整门禁（AGENTS.md §14.10）。")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
