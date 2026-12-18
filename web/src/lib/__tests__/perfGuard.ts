/** perf 车道的 CI 判定开关（#1733）。
 *
 * 口径（#1540 终报 §4.3/§8 草稿 3）：CI 只判机器无关判据（比例探测器 <8 等相对量 +
 * 正确性断言）；绝对计时预算随机器争用漂移，**CI 模式下只记录不判定**，本地
 * `pnpm test:perf` 仍按原预算硬判。开关 = 环境变量 `PERF_CI_MODE=1`（nightly perf
 * job 设为 1）；记录输出 = `PERF_CI_RECORD=<jsonl 路径>`（未设则只打印）。
 *
 * 本文件放在 `__tests__/` 下：不是产品面（`scripts/e2e_scope.py` 对 `/__tests__/`
 * 未映射只 warning），默认 vitest 车道只收集 `*.test.*`，不会把本文件当用例。
 */
// @ts-expect-error node 内置模块没有声明（web 的 tsconfig 只带 vite/client）
import { appendFileSync } from 'node:fs';
// @ts-expect-error node 内置模块没有声明
import { env } from 'node:process';

export interface AbsoluteBudgetOptions {
  /** 比较用 `<=`（默认严格 `<`）。 */
  inclusive?: boolean;
  /** 等价的本地断言原文，落记录用（便于回看 CI 降级前判的是什么）。 */
  budgetNote?: string;
}

/** 当前是否处于 CI 判定模式（`PERF_CI_MODE=1`）。 */
export function isPerfCiMode(): boolean {
  return env.PERF_CI_MODE === '1';
}

/** 记录文件写失败的告警只打一次（写失败不转红，见下方容错说明）。 */
let recordWriteWarned = false;

/** 重置「只告警一次」状态：仅供测试的 afterEach 隔离（生产不调用）。 */
export function resetPerfGuardWarnState(): void {
  recordWriteWarned = false;
}

function appendRecord(recordPath: string, record: Record<string, unknown>): void {
  try {
    appendFileSync(recordPath, JSON.stringify(record) + '\n', 'utf8');
  } catch (err) {
    /* CI 里绝对值只是记录：记录文件写失败是基础设施问题，让 job 红会与
     * 「比例探测器/正确性断言红（真回潮）」不可区分（#1733 复审 P3）。日志里的
     * `PERF_CI_ABSOLUTE` 行仍在，丢掉的是 JSONL 副本。 */
    if (!recordWriteWarned) {
      recordWriteWarned = true;
      console.warn(`PERF_CI_RECORD write failed (${recordPath}): ${String(err)}`);
    }
  }
}

/** 绝对计时预算断言：本地照常硬判；CI 模式只记录（打印 + 可选 JSONL）。
 *
 *  非有限读数（NaN/undefined 传播）不容静默放行：本地抛错（旧 `toBeLessThan`
 *  在 NaN 上同样失败），CI 记为 `invalid: true` 且 `overBudget: true`。 */
export function expectAbsoluteBudget(
  label: string,
  observed: number,
  budget: number,
  unit: string,
  opts: AbsoluteBudgetOptions = {},
): void {
  const finite = Number.isFinite(observed) && Number.isFinite(budget);
  const overBudget = !finite || (opts.inclusive ? observed > budget : observed >= budget);
  if (isPerfCiMode()) {
    const record = {
      mode: 'ci-record-only',
      label,
      observed: Number.isFinite(observed) ? observed : String(observed),
      budget,
      unit,
      inclusive: Boolean(opts.inclusive),
      invalid: !finite,
      overBudget,
      note: opts.budgetNote ?? 'absolute timing budget: recorded only in CI (#1733)',
    };
    console.log('PERF_CI_ABSOLUTE ' + JSON.stringify(record));
    if (!finite) {
      console.warn(`PERF_CI_ABSOLUTE invalid non-finite reading (${label}): observed=${String(observed)}`);
    }
    const recordPath = env.PERF_CI_RECORD;
    if (recordPath) appendRecord(recordPath, record);
    return;
  }
  if (!finite) {
    throw new Error(`expected finite ${unit} reading for ${label}, got observed=${String(observed)} budget=${String(budget)}`);
  }
  if (opts.inclusive) {
    if (observed > budget) {
      throw new Error(`expected ${observed}${unit} to be <= ${budget}${unit} (${label})`);
    }
    return;
  }
  if (observed >= budget) {
    throw new Error(`expected ${observed}${unit} to be < ${budget}${unit} (${label})`);
  }
}
