/** #1732：`withTurnAt` 的 `Map<step_id, index>` 侧索引测试。
 *
 * 覆盖：五形态（a 尾快路 / b 回指 / c 新轮登记 / d supersede 后回指 / e 恢复续轮继承）
 * + 重复 step_id 退化（f）+ 护栏（抛错不登记、旧快照共享已增长 Map）+ 同族
 * locateToolHostTurn + projectHistory 重建同构。索引契约权威说明见
 * `ConversationState.turnIndexByStep`（types.ts）。 */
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
  // 注：(a) 里 Map 也登记了 step 3 → 2，所以它不是尾快路存在性的唯一判据——
  // 真正钉住「尾快路仍存在」的是 (f) 第二条（尾轮重复 step_id 时尾快路命中尾轮，
  // 而非索引首匹配）；本条只验证尾部 delta 的落点与引用稳定。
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
  it('护栏：投影分支抛错不登记索引，旧快照重投同事件不抛且正常投影', () => {
    let reads = 0;
    const flaky = {
      type: EventType.USER_MESSAGE,
      seq: 1,
      run_id: 'r',
      step_id: 1,
      time: '2026-10-20T00:00:00Z',
      data: {
        step: 1,
        get content(): string {
          if (reads === 0) {
            reads += 1;
            throw new Error('transient projection failure');
          }
          return 'q1';
        },
      },
    } as unknown as AgentEvent;
    const s = initConversation('s');
    expect(() => applyEvent(s, flaky)).toThrow('transient projection failure');
    // 抛错不登记：旧快照 turns 仍空、共享 Map 无 step 1（at-least-once 重投可重投影）。
    expect(s.turns).toHaveLength(0);
    expect(s.turnIndexByStep.has(1)).toBe(false);
    const next = applyEvent(s, flaky);
    expect(next.turns).toHaveLength(1);
    expect(next.turns[0].step_id).toBe(1);
    expect(next.turns[0].user_message).toBe('q1');
    expect(next.turnIndexByStep.get(1)).toBe(0);
  });

  it('护栏：旧快照共享已增长 Map，引用新轮 step 的 delta 不抛且建本快照新轮', () => {
    // s 停在 1 轮（step 1）；派生链 g 继续长到 4 轮（step 1..4），共享 Map 已有 4→3。
    // #1731：turns 改为可变共享数组后，单靠追加会让 s.turns 与 g.turns 是同一个数组
    //（s 看到 4 轮，无「本快照越界」可测）；这里先让 g 从一次 `RUN_COMPLETED` 派生——
    // finalizeRun 整体 reassign turns 数组（票面排除的路径，数组在此分叉），而索引 Map
    // 仍共享——于是 s 保持自己的 1 轮数组 + 共享已增长 Map，正是本护栏要钉的组合。
    let s = initConversation('s');
    s = applyEvent(s, userMsg(1, 1));
    let g = applyEvent(s, ev({ type: EventType.RUN_COMPLETED, seq: 2, data: {} }));
    g = applyEvent(g, userMsg(2, 3));
    g = applyEvent(g, userMsg(3, 5));
    g = applyEvent(g, userMsg(4, 7));
    expect(s.turns).toHaveLength(1);
    expect(g.turns).toHaveLength(4);
    expect(g.turnIndexByStep.get(4)).toBe(3);
    // 旧快照 s 上引用 step 4：旧下标 3 越界（s.turns 只有 1 项）⇒ 护栏按未登记处理，
    // 建本快照新轮（index 1）；但**不写回**共享 Map（复审修复轮2 P2-1：4→3 对更长
    // 派生链仍有效，已有条目绝不改写）。
    const next = applyEvent(s, delta(4, 'Z'));
    expect(next.turns).toHaveLength(2);
    expect(next.turns[1].step_id).toBe(4);
    expect(next.turns[1].model.text).toBe('Z');
    expect(next.turnIndexByStep.get(4)).toBe(3);
    // 同快照再引用 step 4：tail 快路命中（不重复建轮）。
    const again = applyEvent(next, delta(4, 'Y'));
    expect(again.turns).toHaveLength(2);
    expect(again.turns[1].model.text).toBe('ZY');
    // 更长派生链 g 的尾轮仍是 step 4 ⇒ 尾快路照常命中且 Map 条目仍是 g 自己的 3。
    const gNext = applyEvent(g, delta(4, 'G'));
    expect(gNext.turns).toHaveLength(4);
    expect(gNext.turns[3].model.text).toBe('G');
    expect(gNext.turnIndexByStep.get(4)).toBe(3);
  });

  it('护栏：旧快照不写回共享 Map，长链后续非尾回指 step 4 仍原地更新不造重复轮', () => {
    // s 停在 1 轮（step 1）；派生链 g 长到 4 轮（step 1..4），共享 Map 有 4→3。
    // #1731：同上一例——用一次 `RUN_COMPLETED` 让 turns 数组在 g 处分叉、Map 仍共享。
    let s = initConversation('s');
    s = applyEvent(s, userMsg(1, 1));
    let g = applyEvent(s, ev({ type: EventType.RUN_COMPLETED, seq: 2, data: {} }));
    g = applyEvent(g, userMsg(2, 3));
    g = applyEvent(g, userMsg(3, 5));
    g = applyEvent(g, userMsg(4, 7));
    // 旧快照 s 引用 step 4：护栏按未登记建本快照新轮，但**不得写回**共享 Map
    // （4→3 对更长派生链仍有效）。
    const sNext = applyEvent(s, delta(4, 'Z'));
    expect(sNext.turns).toHaveLength(2);
    expect(sNext.turns[1].step_id).toBe(4);
    expect(sNext.turnIndexByStep.get(4)).toBe(3);
    // 长链 g 再长一轮 step 5（5→4），此时 step 4 成为非尾轮。
    const g5 = applyEvent(g, userMsg(5, 9));
    expect(g5.turns).toHaveLength(5);
    expect(g5.turnIndexByStep.get(5)).toBe(4);
    const prevT3 = g5.turns[3];
    // 非尾回指 step 4：索引仍命中 index 3 ⇒ 原地更新、不新增重复轮。
    const gBack = applyEvent(g5, delta(4, 'G'));
    expect(gBack.turns).toHaveLength(5);
    expect(gBack.turns[3].step_id).toBe(4);
    expect(gBack.turns[3].model.text).toBe('G');
    expect(gBack.turns[3]).not.toBe(prevT3);
    expect(gBack.turnIndexByStep.get(4)).toBe(3);
  });

  it('护栏：旧快照共享已增长 Map 且下标在界内但 step 失配，同样按未登记建新轮', () => {
    const s = threeTurns(); // turns=[1,2,3]，尾轮是 step 3
    // 人为制造失配：共享 Map 把 step 2 指向 index 0（step 1）。仅防御路径。
    s.turnIndexByStep.set(2, 0);
    const prevT2 = s.turns[1];
    const next = applyEvent(s, delta(2, 'Q'));
    expect(next.turns).toHaveLength(4);
    expect(next.turns[3].step_id).toBe(2);
    expect(next.turns[3].model.text).toBe('Q');
    expect(next.turns[1]).toBe(prevT2);
    // 失配条目同样不写回（append-only 无例外）：Map 保持原值 0。
    expect(next.turnIndexByStep.get(2)).toBe(0);
  });

  it('#1731 组合语义：共享已增长 Map + 共享可变 turns 数组 ⇒ 旧快照的 turns 写穿（看到新轮与尾部原地更新）', () => {
    let s = initConversation('s');
    s = applyEvent(s, userMsg(1, 1));
    let g = s;
    g = applyEvent(g, userMsg(2, 3));
    g = applyEvent(g, userMsg(3, 5));
    g = applyEvent(g, userMsg(4, 7));
    // 两侧同一数组、同一 Map：旧快照 s 看到 4 轮与已登记索引（写穿，ADR-0059）。
    expect(s.turns).toBe(g.turns);
    expect(s.turns).toHaveLength(4);
    expect(s.turnIndexByStep.get(4)).toBe(3);
    // 旧快照上引用尾轮 step 4：尾快路命中写穿数组里的该元素（不新增轮、不改 Map）。
    const prevT4 = s.turns[3];
    const next = applyEvent(s, delta(4, 'Z'));
    expect(next.turns).toBe(g.turns);
    expect(next.turns).toHaveLength(4);
    expect(next.turns[3].step_id).toBe(4);
    expect(next.turns[3].model.text).toBe('Z');
    expect(next.turns[3]).not.toBe(prevT4);
    expect(next.turnIndexByStep.get(4)).toBe(3);
    // 版本号按快照链递增（旧快照 s 的版本号不写穿）：next 只比 s 的旧读数多 1。
    expect(next.turnsVersion).toBe(s.turnsVersion + 1);
  });

  it('#1731 组合语义：非尾回指经共享 Map 命中并原地替换共享 turns 数组中的元素', () => {
    let s = initConversation('s');
    s = applyEvent(s, userMsg(1, 1));
    let g = s;
    g = applyEvent(g, userMsg(2, 3));
    g = applyEvent(g, userMsg(3, 5));
    const prevT1 = g.turns[0];
    const next = applyEvent(s, delta(1, 'W'));
    expect(next.turns).toBe(g.turns);
    expect(next.turns).toHaveLength(3);
    expect(next.turns[0].step_id).toBe(1);
    expect(next.turns[0].model.text).toBe('W');
    expect(next.turns[0]).not.toBe(prevT1);
    expect(next.turnIndexByStep.get(1)).toBe(0);
  });

  it('真实登记路径（不手写 Map）：缺条目的 step 经 applyEvent 建新轮即登记，之后非尾回指命中索引不再造轮', () => {
    // 能否经 applyEvent「自然」产生重复 step_id？不能：Map 登记后同 step 只会命中，
    // 缺条目的新轮是唯一建轮路径；重复 step_id 只可能来自历史/合成状态。本用例因此
    // 合成 turns（Map 由 initConversation 新建、不手写），但登记与命中全走 applyEvent：
    const seeded = {
      ...initConversation('s'),
      turns: [turnOf(1, 'first'), turnOf(1, 'second'), turnOf(2, 'third')],
    };
    expect(seeded.turnIndexByStep.size).toBe(0);
    const a = applyEvent(seeded, delta(1, 'X'));
    // 无条目 ⇒ 建新轮（index 3）并在 fn 成功后登记 1→3；既有同 step 轮不动。
    expect(a.turns).toHaveLength(4);
    expect(a.turns[3].step_id).toBe(1);
    expect(a.turns[3].model.text).toBe('X');
    expect(a.turnIndexByStep.get(1)).toBe(3);
    expect(a.turns[0].model.text).toBe('first');
    expect(a.turns[1].model.text).toBe('second');
    // 再建 step 3 新轮（index 4）让登记过的 step 1 成为非尾轮。
    const b = applyEvent(a, userMsg(3, 9));
    expect(b.turns).toHaveLength(5);
    expect(b.turnIndexByStep.get(3)).toBe(4);
    // 非尾回指 step 1：索引命中 index 3（不重复建轮），其它轮引用不变。
    const prevT0 = b.turns[0];
    const prevT4 = b.turns[4];
    const c = applyEvent(b, delta(1, 'Y'));
    expect(c.turns).toHaveLength(5);
    expect(c.turns[3].model.text).toBe('XY');
    expect(c.turns[0]).toBe(prevT0);
    expect(c.turns[4]).toBe(prevT4);
    expect(c.turnIndexByStep.get(1)).toBe(3);
  });

  it('同族 locateToolHostTurn：尾快路命中（末轮含该 tool，事件 step 指向末轮）', () => {
    let s = threeTurns();
    s = applyEvent(s, ev({ type: EventType.TOOL_CALL, step_id: 3, data: { tool_call_id: 'tc-last', tool_name: 'bash', args: {} } }));
    const prevT1 = s.turns[0];
    const prevT2 = s.turns[1];
    const next = applyEvent(s, ev({
      type: EventType.TOOL_RESULT,
      step_id: 3,
      data: { tool_call_id: 'tc-last', content: JSON.stringify({ ok: true, data: {} }) },
    }));
    expect(next.turns[2].tools[0].status).toBe('success');
    expect(next.turns[0]).toBe(prevT1);
    expect(next.turns[1]).toBe(prevT2);
    expect(next.turnIndexByStep.get(3)).toBe(2);
  });

  it('同族 locateToolHostTurn：索引命中宿主不含该 tool ⇒ 回退找到含 tool 的宿主轮并更新它', () => {
    let s = threeTurns();
    // tc-mid 放在 step 2（非尾轮 index 1）。
    s = applyEvent(s, ev({ type: EventType.TOOL_CALL, step_id: 2, data: { tool_call_id: 'tc-mid', tool_name: 'bash', args: {} } }));
    const prevT1 = s.turns[0];
    const prevT3 = s.turns[2];
    // 事件 step_id=1：索引命中 step 1（index 0）但该轮不含 tc-mid ⇒ 回退到 index 1（step 2）。
    const next = applyEvent(s, ev({
      type: EventType.TOOL_RESULT,
      step_id: 1,
      data: { tool_call_id: 'tc-mid', content: JSON.stringify({ ok: true, data: {} }) },
    }));
    expect(next.turns[1].tools[0].status).toBe('success');
    expect(next.turns[0]).toBe(prevT1);
    expect(next.turns[2]).toBe(prevT3);
    expect(next.turns).toHaveLength(3);
    expect(next.turnIndexByStep.get(2)).toBe(1);
  });

  it('同族 locateToolHostTurn：重复 step_id + 重复 tool_call_id 退化下回退仍优先同 step 含 tool 轮（与旧 findIndex 等价）', () => {
    // turns=[{step1 无 tool}, {step2 含 tc-dup}, {step1 含 tc-dup}, {step3 空}]，
    // Map 首匹配 1→0、2→1。
    const t0 = turnOf(1, 'a');
    const t1 = { ...turnOf(2, 'b'), tools: [{ tool_call_id: 'tc-dup', name: 'bash', args: {}, status: 'running' as const }] };
    const t2 = { ...turnOf(1, 'c'), tools: [{ tool_call_id: 'tc-dup', name: 'bash', args: {}, status: 'running' as const }] };
    const t3 = turnOf(3, 'd');
    const seeded = {
      ...initConversation('s'),
      turns: [t0, t1, t2, t3],
      turnIndexByStep: new Map([[1, 0], [2, 1], [3, 3]]),
    };
    const next = applyEvent(seeded, ev({
      type: EventType.TOOL_RESULT,
      step_id: 1,
      data: { tool_call_id: 'tc-dup', content: JSON.stringify({ ok: true, data: {} }) },
    }));
    // 旧实现 findIndex(step===1 && hasTool) → index 2 → 返回 step 1 → withTurnAt(1)
    // 首匹配 index 0（无该 tool）⇒ 无更新。新实现回退同 step 含 tool 优先，落点一致：
    // 不会落到 step 2 的轮（index 1）上，也不会凭空造轮。
    expect(next.turns).toHaveLength(4);
    expect(next.turns[1].tools[0].status).toBe('running');
    expect(next.turns[2].tools[0].status).toBe('running');
    expect(next.turnIndexByStep.get(1)).toBe(0);
  });

});
