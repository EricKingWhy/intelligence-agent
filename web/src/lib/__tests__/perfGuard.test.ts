/** perf 车道 CI 开关 helper 的契约测试（#1733）。
 *
 * 默认 vitest 车道会跑本文件（不是 `*.perf.test.ts`），锁定两条口径：
 *  - 本地模式（PERF_CI_MODE 未置 1）：绝对预算超限照常断言失败；
 *  - CI 模式（PERF_CI_MODE=1）：只记录不判定，并落 JSONL（PERF_CI_RECORD）。
 */
// @ts-expect-error node 内置模块没有声明
import { mkdtempSync, readFileSync, rmSync } from 'node:fs';
// @ts-expect-error node 内置模块没有声明
import { tmpdir } from 'node:os';
// @ts-expect-error node 内置模块没有声明
import { join } from 'node:path';
// @ts-expect-error node 内置模块没有声明
import { env } from 'node:process';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { expectAbsoluteBudget, isPerfCiMode, resetPerfGuardWarnState } from './perfGuard';

const saved = {
  mode: env.PERF_CI_MODE,
  record: env.PERF_CI_RECORD,
};

afterEach(() => {
  resetPerfGuardWarnState();
  if (saved.mode === undefined) delete env.PERF_CI_MODE;
  else env.PERF_CI_MODE = saved.mode;
  if (saved.record === undefined) delete env.PERF_CI_RECORD;
  else env.PERF_CI_RECORD = saved.record;
});

describe('perfGuard（#1733 CI 只判比例探测器）', () => {
  it('本地模式：绝对预算超限抛断言失败', () => {
    delete env.PERF_CI_MODE;
    expect(isPerfCiMode()).toBe(false);
    expect(() => expectAbsoluteBudget('local probe', 12, 10, 'ms')).toThrow();
    expect(() => expectAbsoluteBudget('local inclusive probe', 10, 10, 'ms', { inclusive: true })).not.toThrow();
    expect(() => expectAbsoluteBudget('local inclusive over', 10.01, 10, 'ms', { inclusive: true })).toThrow();
  });

  it('CI 模式：绝对预算超限不抛错，打印记录并落 JSONL', () => {
    const dir = mkdtempSync(join(tmpdir(), 'perf-guard-'));
    try {
      const recordPath = join(dir, 'perf-absolutes.jsonl');
      env.PERF_CI_MODE = '1';
      env.PERF_CI_RECORD = recordPath;
      expect(isPerfCiMode()).toBe(true);
      expect(() => expectAbsoluteBudget('ci probe', 12, 10, 'ms')).not.toThrow();
      const lines = readFileSync(recordPath, 'utf8').trim().split('\n');
      expect(lines).toHaveLength(1);
      expect(JSON.parse(lines[0])).toMatchObject({
        label: 'ci probe',
        observed: 12,
        budget: 10,
        unit: 'ms',
        overBudget: true,
      });
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  });

  it('CI 模式：未超限时同样记录（overBudget=false）', () => {
    env.PERF_CI_MODE = '1';
    delete env.PERF_CI_RECORD;
    const logSpy = vi.spyOn(console, 'log').mockImplementation(() => {});
    try {
      expect(() => expectAbsoluteBudget('ci within budget', 3, 10, 'ms')).not.toThrow();
      const printed = logSpy.mock.calls.map((call) => String(call[0])).filter((line) => line.startsWith('PERF_CI_ABSOLUTE '));
      expect(printed).toHaveLength(1);
      expect(JSON.parse(printed[0].slice('PERF_CI_ABSOLUTE '.length))).toMatchObject({
        label: 'ci within budget',
        observed: 3,
        budget: 10,
        overBudget: false,
        invalid: false,
      });
    } finally {
      logSpy.mockRestore();
    }
  });

  it('非有限读数（NaN/undefined）：本地抛错，CI 记为 invalid 且 overBudget', () => {
    delete env.PERF_CI_MODE;
    expect(() => expectAbsoluteBudget('local NaN', Number.NaN, 10, 'ms')).toThrow(/finite/);
    expect(() => expectAbsoluteBudget('local undefined', undefined as unknown as number, 10, 'ms')).toThrow(/finite/);

    env.PERF_CI_MODE = '1';
    const dir = mkdtempSync(join(tmpdir(), 'perf-guard-nan-'));
    try {
      const recordPath = join(dir, 'perf-absolutes.jsonl');
      env.PERF_CI_RECORD = recordPath;
      const logSpy = vi.spyOn(console, 'log').mockImplementation(() => {});
      const warnSpy = vi.spyOn(console, 'warn').mockImplementation(() => {});
      try {
        expect(() => expectAbsoluteBudget('ci NaN', Number.NaN, 10, 'ms')).not.toThrow();
        expect(warnSpy).toHaveBeenCalled();
        const record = JSON.parse(readFileSync(recordPath, 'utf8').trim());
        expect(record).toMatchObject({ label: 'ci NaN', invalid: true, overBudget: true, observed: 'NaN' });
        expect(logSpy.mock.calls.some((call) => String(call[0]).includes('"invalid":true'))).toBe(true);
      } finally {
        logSpy.mockRestore();
        warnSpy.mockRestore();
      }
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  });

  it('CI 模式：记录文件不可写不抛错（只告警，不把绝对值变成红）', () => {
    const dir = mkdtempSync(join(tmpdir(), 'perf-guard-unwritable-'));
    try {
      env.PERF_CI_MODE = '1';
      env.PERF_CI_RECORD = join(dir, 'nested', 'out.jsonl');
      const logSpy = vi.spyOn(console, 'log').mockImplementation(() => {});
      const warnSpy = vi.spyOn(console, 'warn').mockImplementation(() => {});
      try {
        expect(() => expectAbsoluteBudget('ci unwritable record', 1, 10, 'ms')).not.toThrow();
        expect(warnSpy.mock.calls.some((call) => String(call[0]).includes('PERF_CI_RECORD write failed'))).toBe(true);
      } finally {
        logSpy.mockRestore();
        warnSpy.mockRestore();
      }
    } finally {
      rmSync(dir, { recursive: true, force: true });
    }
  });
});
