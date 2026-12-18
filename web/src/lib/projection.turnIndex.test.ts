/** #1732：`withTurnAt` 的 `Map<step_id, index>` 侧索引契约。
 *
 * 五形态 + 重复 step_id 退化：
 *   (a) 尾部快路命中；(b) 回指首/中/末轮；(c) 新轮登记；(d) supersede 后回指；
 *   (e) 恢复续轮继承；(f) 重复 `step_id` 退化（首匹配 / 既有尾部命中语义）。
 * 索引是投影派生物：不进 SessionEvent/持久化，projectHistory 与增量 applyEvent 同构。
 */
import { describe, expect, it } from 'vitest';
import type { AgentEvent, Turn } from '../types';
import { EventType } from '../types';
import { applyEvent, initConversation, projectHistory } from './projection';

function ev(partial: Partial<AgentEvent> & { type: string }): AgentEvent {
  return { data: {}, seq: null, run_id: 'r', step_id: null, time: '2026-10-20T00:00:00Z', ...partial };
}

function userMsg(step: number, seq: number, content = `q${step}`): AgentEvent {
  return ev({ type: EventType.USER_MESSAGE, seq, step_id: step, data: { content, step } });
}

function modelDone(step: number, seq: number, content = `a${step}`): AgentEvent {
  return ev({ type: EventType.MODEL_COMPLETED, seq, step_id: step, data: { content, step } });
}

function delta(step: number, text: string): AgentEvent {
  return ev({ type: EventType.TEXT_DELTA, step_id: step, data: { delta: text } });
}

function turnOf(step: number, text: string): Turn {
  return {
    step_id: step,
    user_message: '',
    model: { text, status: 'done' },
    segments: [{ text, status: 'done' }],
    tools: [],
    activities: [{ kind: 'model', index: 0 }],
    status: 'done',
    reasoningById: {},
    turn_index: null,
    user_message_seq: null,
  };
}

/** 建 3 轮（step 1/2/3，均 done）。 */
function threeTurns(): ReturnType<typeof initConversation> {
  let s = initConversation('s');
  for (const [step, seq] of [[1, 1], [2, 3], [3, 5]] as const) {
    s = applyEvent(s, userMsg(step, seq));
    s = applyEvent(s, modelDone(step, seq + 1));
  }
  return s;
}

describe('#1732 withTurnAt side-index', () => {
  it('(a) 尾部快路命中：尾轮 delta 落尾轮，索引不变', () => {
    const s = threeTurns();
    expect(Array.from(s.turnIndexByStep.entries())).toEqual([[1, 0], [2, 1], [3, 2]]);
    const prevT1 = s.turns[0];
    const next = applyEvent(s, delta(3, '!'));
    expect(next.turns[2].model.text).toBe('a3!');
    expect(next.turns[0]).toBe(prevT1);
    expect(next.turns).toHaveLength(3);
    expect(Array.from(next.turnIndexByStep.entries())).toEqual([[1, 0], [2, 1], [3, 2]]);
  });

  it('(b) 回指首轮：O(1) 命中索引，其它轮引用不变', () => {
    const s = threeTurns();
    const prevT2 = s.turns[1];
    const prevT3 = s.turns[2];
    const next = applyEvent(s, delta(1, 'X'));
    expect(next.turns[0].model.text).toBe('a1X');
    expect(next.turns[1]).toBe(prevT2);
    expect(next.turns[2]).toBe(prevT3);
    expect(next.turnIndexByStep.get(1)).toBe(0);
  });

  it('(b) 回指中间轮：O(1) 命中索引，首/末轮引用不变', () => {
    const s = threeTurns();
    const prevT1 = s.turns[0];
    const prevT3 = s.turns[2];
    const next = applyEvent(s, delta(2, 'Y'));
    expect(next.turns[1].model.text).toBe('a2Y');
    expect(next.turns[0]).toBe(prevT1);
    expect(next.turns[2]).toBe(prevT3);
    expect(next.turnIndexByStep.get(2)).toBe(1);
  });

  it('(c) 新轮登记：新轮立即入索引（首写保留首个下标）', () => {
    const s = threeTurns();
    const next = applyEvent(s, userMsg(4, 7));
    expect(next.turns).toHaveLength(4);
    expect(next.turnIndexByStep.get(4)).toBe(3);
    expect(Array.from(next.turnIndexByStep.entries())).toEqual([[1, 0], [2, 1], [3, 2], [4, 3]]);
    // 新轮之后的尾部事件也命中它（快路）
    const grown = applyEvent(next, modelDone(4, 8));
    expect(grown.turns[3].model.text).toBe('a4');
    expect(grown.turns).toHaveLength(4);
  });

  it('(c) 新轮登记后，再建新轮再回指先前新轮：索引命中，不重复造轮', () => {
    let s = threeTurns();
    s = applyEvent(s, userMsg(4, 7));
    s = applyEvent(s, modelDone(4, 8));
    s = applyEvent(s, userMsg(5, 9));
    const prevT4 = s.turns[3];
    const next = applyEvent(s, delta(4, 'Z'));
    expect(next.turns).toHaveLength(5);
    expect(next.turns[3].model.text).toBe('a4Z');
    expect(next.turns[3]).not.toBe(prevT4);
    expect(next.turns[2].model.text).toBe('a3');
    expect(next.turnIndexByStep.get(4)).toBe(3);
  });

  it('(d) supersede 后回指：轮不删不重排、索引不变，旧轮仍可命中', () => {
    let s = initConversation('s');
    s = applyEvent(s, userMsg(1, 1, 'q1'));
    s = applyEvent(s, ev({ type: EventType.RUN_STARTED, seq: 2, data: { turn_index: 1 } }));
    s = applyEvent(s, modelDone(1, 3, 'a1'));
    s = applyEvent(s, ev({ type: EventType.RUN_COMPLETED, seq: 4, data: {} }));
    s = applyEvent(s, userMsg(2, 5, 'q2'));
    s = applyEvent(s, ev({ type: EventType.RUN_STARTED, seq: 6, data: { turn_index: 2 } }));
    s = applyEvent(s, modelDone(2, 7, 'a2'));
    s = applyEvent(s, ev({ type: EventType.MESSAGE_SUPERSEDED, seq: 8, data: { superseded_seq: 1 } }));
    expect(s.turns.map((t) => t.superseded === true)).toEqual([true, false]);
    expect(s.turns).toHaveLength(2);
    expect(Array.from(s.turnIndexByStep.entries())).toEqual([[1, 0], [2, 1]]);
    const prevT2 = s.turns[1];
    const next = applyEvent(s, delta(1, 'W'));
    expect(next.turns).toHaveLength(2);
    expect(next.turns[0].model.text).toBe('a1W');
    expect(next.turns[0].superseded).toBe(true);
    expect(next.turns[1]).toBe(prevT2);
    expect(next.turnIndexByStep.get(1)).toBe(0);
  });

  it('(e) 恢复续轮继承：续轮入索引、继承槽只消费一次，随后可回指', () => {
    let s = initConversation('s');
    s = applyEvent(s, ev({ type: EventType.RUN_STARTED, seq: 1, data: { turn_index: 2 } }));
    s = applyEvent(s, ev({ type: EventType.RUN_PAUSED, seq: 2, data: { reason: 'budget_exhausted' } }));
    s = applyEvent(s, ev({ type: EventType.RUN_RESUMED, seq: 3, data: { budget_version: 2 } }));
    s = applyEvent(s, ev({ type: EventType.MODEL_STARTED, seq: 4, step_id: 1, data: { step: 1 } }));
    s = applyEvent(s, ev({ type: EventType.MODEL_STARTED, seq: 5, step_id: 2, data: { step: 2 } }));
    expect(s.turns.map((t) => t.turn_index)).toEqual([2, null]);
    expect(Array.from(s.turnIndexByStep.entries())).toEqual([[1, 0], [2, 1]]);
    const prevT2 = s.turns[1];
    const next = applyEvent(s, delta(1, 'R'));
    expect(next.turns).toHaveLength(2);
    expect(next.turns[0].model.text).toBe('R');
    expect(next.turns[0].turn_index).toBe(2);
    expect(next.turns[1]).toBe(prevT2);
  });

  it('(f) 重复 step_id 退化：非尾部按索引首匹配（与 findIndex 首匹配一致）', () => {
    const seeded = {
      ...initConversation('s'),
      turns: [turnOf(1, 'first'), turnOf(1, 'second'), turnOf(2, 'third')],
      turnIndexByStep: new Map([[1, 0], [2, 2]]),
    };
    const prevSecond = seeded.turns[1];
    const prevThird = seeded.turns[2];
    const next = applyEvent(seeded, delta(1, 'X'));
    expect(next.turns[0].model.text).toBe('firstX');
    expect(next.turns[1]).toBe(prevSecond);
    expect(next.turns[2]).toBe(prevThird);
    expect(next.turns).toHaveLength(3);
    expect(next.turnIndexByStep.get(1)).toBe(0);
  });

  it('(f) 重复 step_id 退化：尾部重复沿用既有尾部快路命中（不改语义）', () => {
    const seeded = {
      ...initConversation('s'),
      turns: [turnOf(1, 'first'), turnOf(2, 'second-1'), turnOf(2, 'second-2')],
      turnIndexByStep: new Map([[1, 0], [2, 1]]),
    };
    const prevT1 = seeded.turns[0];
    const prevT2First = seeded.turns[1];
    const next = applyEvent(seeded, delta(2, 'X'));
    // 旧实现：tail 快路优先于 findIndex 首匹配 → 命中尾轮（既有 broken 不变量行为）
    expect(next.turns[2].model.text).toBe('second-2X');
    expect(next.turns[1]).toBe(prevT2First);
    expect(next.turns[0]).toBe(prevT1);
    // 索引保持首写下标（尾部快路不覆盖 Map）
    expect(next.turnIndexByStep.get(2)).toBe(1);
  });

  it('同族 locateToolHostTurn：step 定位宿主轮复用索引（非尾轮）', () => {
    let s = threeTurns();
    s = applyEvent(s, ev({ type: EventType.TOOL_CALL, step_id: 1, data: { tool_call_id: 'tc-old', tool_name: 'bash', args: {} } }));
    const prevT2 = s.turns[1];
    const prevT3 = s.turns[2];
    const next = applyEvent(s, ev({
      type: EventType.TOOL_RESULT,
      step_id: 1,
      data: { tool_call_id: 'tc-old', content: JSON.stringify({ ok: true, data: {} }) },
    }));
    expect(next.turns[0].tools[0].status).toBe('success');
    expect(next.turns[1]).toBe(prevT2);
    expect(next.turns[2]).toBe(prevT3);
    expect(next.turnIndexByStep.get(1)).toBe(0);
  });

  it('索引可重建且不进事件：projectHistory 与增量 applyEvent 索引/turns 同构', () => {
    const events: AgentEvent[] = [
      userMsg(1, 1),
      ev({ type: EventType.RUN_STARTED, seq: 2, data: { turn_index: 1 } }),
      modelDone(1, 3),
      ev({ type: EventType.RUN_COMPLETED, seq: 4, data: {} }),
      userMsg(2, 5),
      ev({ type: EventType.RUN_STARTED, seq: 6, data: { turn_index: 2 } }),
      modelDone(2, 7),
      delta(1, 'X'),
      ev({ type: EventType.MESSAGE_SUPERSEDED, seq: 8, data: { superseded_seq: 1 } }),
    ];
    const live = events.reduce(applyEvent, initConversation('s'));
    const history = projectHistory('s', events);
    expect(Array.from(history.turnIndexByStep.entries())).toEqual(
      Array.from(live.turnIndexByStep.entries()),
    );
    expect(history.turns).toEqual(live.turns);
    // 索引只在投影状态上：事件日志 verbatim，无索引字段
    for (const e of history.events) {
      expect(Object.prototype.hasOwnProperty.call(e, 'turnIndexByStep')).toBe(false);
    }
    expect(JSON.stringify(history.events)).not.toContain('turnIndexByStep');
  });
});
