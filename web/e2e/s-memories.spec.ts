/** 场景 S（MEM-5 / #160）：记忆管理 UI——列表 / 分页 / 单条硬删二次确认 / 失败回滚 / 降级态。
 *
 *  契约来源：issue #160 AC1–AC6 + 后端 `src/agent_harness/web/memory.py`。
 *
 *  为什么断言"关掉再打开"：AC3 明确要求"不得只做本地隐藏"（不变量 #22）。只断言
 *  "点了删除行就消失"是**两种实现都能通过**的——本地 filter 一下也能消失。所以
 *  成功路径必须再打开一次面板：那一行不在 = 后端状态真的变了（mock 有状态，
 *  见 fixtures.ts 的 memories 分支）。
 */

import { expect, test, type Page } from '@playwright/test';
import { T, clickTopBarMenuItem, routeApi, type MemoryFixture } from './fixtures';

/** 记忆 fixture（时间戳统一用 fixtures 的 T，方便断言 datetime 原值透传）。
 *  V1 行仍带 `scope`（user/session）；这是与 V2 身份路由无关的另一个子系统。 */
const mem = (id: string, content: string, over: Partial<MemoryFixture> = {}): MemoryFixture => ({
  id,
  content,
  scope: 'user',
  metadata: {},
  created_at: T,
  ...over,
});

const SHORT = mem('m-1', '用户偏好简洁的中文回答，不要客套话。');
const OTHER = mem('m-2', '用户的项目在 D:/repos 下。');
/** > 180 字符 → 触发折叠 + 展开按钮（AC1 要求 content 可见：全文必须读得到）。 */
const LONG = mem('m-3', `用户详细偏好：${'细节'.repeat(120)}`);

const panel = (page: Page) => page.locator('.memory-panel');
const row = (page: Page, text: string) => page.locator('.memory-row', { hasText: text });

/** 从顶栏入口打开记忆面板（两次点击之间有请求，等列表稳定由调用方断言）。
 *  #1396：入口已收进顶栏「更多工具」菜单（`menuitem`，不是常驻 `button`）。 */
async function openMemories(page: Page): Promise<void> {
  await clickTopBarMenuItem(page, '记忆管理');
  await expect(panel(page)).toBeVisible();
}

/** 关闭面板：底部「关闭」按钮（头部那个 X 的 aria-label 也叫"关闭"，必须限定在
 *  动作区——否则 strict mode 命中两个）。 */
async function closeMemories(page: Page): Promise<void> {
  await panel(page).locator('.project-dialog-actions').getByRole('button', { name: '关闭' }).click();
  await expect(panel(page)).toBeHidden();
}

test('AC1：列表按后端分页渲染 content / 创建时间；"加载更多"真的翻页', async ({ page }) => {
  const requested: string[] = [];
  const many: MemoryFixture[] = Array.from({ length: 55 }, (_, i) =>
    mem(`p-${i}`, `第 ${i} 条记忆`, { scope: i % 10 === 3 ? 'session' : 'user' }),
  );
  await routeApi(page, {
    memories: many,
    onMemoriesGet: (route) => {
      requested.push(new URL(route.request().url()).search);
      return false; // 交给 fixtures 的默认分页分支
    },
  });
  await page.goto('/');
  await openMemories(page);

  // 首屏一页（不一次拉全量）：后端默认页大小 50。dev 下 StrictMode 会把挂载
  // effect 跑两遍（第二次只是重复同一页），所以断言"翻页前**没有任何** offset>0
  // 的请求"，而不是给请求编号——编号会随 StrictMode 抖动。
  await expect(page.locator('.memory-row')).toHaveCount(50);
  expect(requested.length).toBeGreaterThan(0);
  expect(requested.every((s) => s.includes('limit=50') && s.includes('offset=0'))).toBe(true);
  expect(await row(page, '第 0 条记忆').count()).toBe(1);

  // AC1：三个字段都在场。时间**原样透传** ISO（展示层格式化由 lib/memory 负责，
  // 这里锁的是契约字段没被改写/丢弃）。
  const first = row(page, '第 0 条记忆');
  await expect(first.locator('.memory-time')).toHaveAttribute('datetime', T);
  await expect(first.locator('.memory-time')).not.toHaveText('');
  // V1 行的 scope 如实渲染（user/session 都有行，未知值不会被当成 user）。
  // #1495 只退役 V2 的 `user_global` / `project` 路由，V1 这层不属于本票。
  await expect(first.locator('.memory-scope')).toHaveText('用户');
  await expect(row(page, '第 3 条记忆').locator('.memory-scope')).toHaveText('会话');

  // "加载更多"→ offset = 已显示条数；到底则显示"已全部加载"（不再伪造下一页）。
  await page.getByRole('button', { name: '加载更多' }).click();
  await expect(page.locator('.memory-row')).toHaveCount(55);
  // 第二页真的发去了后端（offset = 已显示条数），不是前端把一份全量切成两半。
  await expect.poll(() => requested.some((s) => s === '?limit=50&offset=50')).toBe(true);
  await expect(panel(page).locator('.memory-more-end')).toHaveText('已全部加载');
  await expect(panel(page).getByRole('button', { name: '加载更多' })).toHaveCount(0);
});

test('AC1：长正文可展开读全文（删除决定前必须读得到完整内容）', async ({ page }) => {
  await routeApi(page, { memories: [LONG, SHORT] });
  await page.goto('/');
  await openMemories(page);

  const longRow = row(page, '用户详细偏好');
  await expect(longRow.locator('.memory-content')).toHaveClass(/clamped/);
  await longRow.getByRole('button', { name: '展开全文' }).click();
  await expect(longRow.locator('.memory-content')).not.toHaveClass(/clamped/);
  // 短记忆不给展开按钮（多一个控件是噪音）。
  await expect(row(page, '不要客套话').getByRole('button', { name: '展开全文' })).toHaveCount(0);
});

test('AC2 + AC3：删除必须二次确认且写明"删除不可恢复"；确认后后端状态真的变了', async ({ page }) => {
  await routeApi(page, { memories: [SHORT, OTHER] });
  await page.goto('/');
  await openMemories(page);

  // 取消路径：第一次点击只展开确认条，**不发 DELETE**、行不消失。
  const target = row(page, '不要客套话');
  await target.getByRole('button', { name: '删除这条记忆' }).click();
  await expect(target.locator('.memory-confirm')).toContainText('删除不可恢复');
  await expect(target.locator('.memory-confirm')).toContainText('没有回收站');
  await target.getByRole('button', { name: '取消' }).click();
  await expect(target.locator('.memory-confirm')).toHaveCount(0);
  await expect(target).toBeVisible();

  // 确认路径：行消失。
  await target.getByRole('button', { name: '删除这条记忆' }).click();
  await target.getByRole('button', { name: '确认删除' }).click();
  await expect(page.locator('.memory-row', { hasText: '不要客套话' })).toHaveCount(0);
  await expect(row(page, 'D:/repos')).toBeVisible(); // 只删这一条

  // AC3 的**关键**断言：关掉面板再打开（重新 GET 后端）——那条依然不在。
  // 本地隐藏的实现在这里必然变红。
  await closeMemories(page);
  await expect(panel(page)).toBeHidden();
  await openMemories(page);
  await expect(page.locator('.memory-row', { hasText: '不要客套话' })).toHaveCount(0);
  await expect(row(page, 'D:/repos')).toBeVisible();
});

test('AC3：删除失败 → UI 回滚（该行仍在）+ 显示后端拒绝原因', async ({ page }) => {
  await routeApi(page, { memories: [SHORT, OTHER], memoryDeniedIds: ['m-1'] });
  await page.goto('/');
  await openMemories(page);

  const target = row(page, '不要客套话');
  await target.getByRole('button', { name: '删除这条记忆' }).click();
  await target.getByRole('button', { name: '确认删除' }).click();

  // 403 = 领域层归属校验：错误留在**这一行**的确认条里（不是整面横幅），
  // 且原文是后端 detail（前端不翻译成自己的话）。断言用真后端那句英文原文
  // （`PermissionError("Memory belongs to a different namespace")`）——mock 的
  // detail 编错会让这条用例变成"前端与我的假后端一致"的自我实现。
  await expect(target.locator('.project-error')).toContainText(
    'Memory belongs to a different namespace',
  );
  await expect(target).toBeVisible(); // 回滚：行没有被隐藏掉
  await expect(target.locator('.memory-confirm')).toBeVisible(); // 确认条留在原地可重试

  // 回滚来自**权威重拉**（不是本地把行塞回来）：关掉再打开，该行仍在后端。
  await closeMemories(page);
  await openMemories(page);
  await expect(row(page, '不要客套话')).toBeVisible();
});

test('AC3：这条在别处已被删（DELETE 404）→ 行随之消失，但失败必须报出来（不能被界面吞掉）', async ({
  page,
}) => {
  await routeApi(page, { memories: [SHORT, OTHER], memoryVanishedIds: ['m-1'] });
  await page.goto('/');
  await openMemories(page);

  const target = row(page, '不要客套话');
  await target.getByRole('button', { name: '删除这条记忆' }).click();
  await target.getByRole('button', { name: '确认删除' }).click();

  // 权威列表里它确实没了（别处已删 → 收敛到"不在"），所以行内错误条随行一起消失。
  await expect(page.locator('.memory-row', { hasText: '不要客套话' })).toHaveCount(0);
  // 但**失败本身**必须可见：404 的后端原文出现在面板级错误条里。
  // 少了这条通道，用户点删除就"什么都没发生"（批次审查发现）。
  const panelError = panel(page).locator('.memory-error');
  await expect(panelError).toContainText('记忆不存在：m-1');
  await expect(row(page, 'D:/repos')).toBeVisible(); // 另一条不受影响

  await panelError.getByRole('button', { name: '知道了' }).click();
  await expect(panelError).toHaveCount(0);
});

test('AC4：记忆未装配（503）→ 如实说"记忆管理未启用"，不伪造空列表、不给无意义的重试', async ({ page }) => {
  const detail = 'memory capability 未启用：请在 CAPABILITIES 中配置 memory。';
  await routeApi(page, { memories: [SHORT], memoryDisabled: detail });
  await page.goto('/');
  await openMemories(page);

  // #1372 改动 9：中性空态（不是红色故障），后端原话收进「技术详情」折叠区。
  const disabled = panel(page).locator('.memory-empty.memory-disabled');
  await expect(disabled).toBeVisible();
  await expect(disabled).toContainText('记忆管理未启用');
  await expect(disabled).toContainText(detail); // 后端原话
  await expect(disabled).toContainText('CAPABILITIES');
  // 未启用 ≠ 空列表：不能显示"还没有记忆"，也不能给"重试"（配置状态重试无用）。
  await expect(disabled).not.toContainText('还没有记忆');
  await expect(panel(page).locator('.memory-empty:not(.memory-disabled)')).toHaveCount(0);
  await expect(panel(page).getByRole('button', { name: '重试' })).toHaveCount(0);
  await expect(panel(page).locator('.memory-loading')).toHaveCount(0);
  // #225：前端不再自己附会一句"这是配置状态而非故障"——那是它对后端状态的断言。
  await expect(disabled).not.toContainText('非故障');
});

test('#225：记忆装配失败（503 + init_failed）→ 说"故障" + 可重试，不得说成"未启用"', async ({
  page,
}) => {
  /* 真机症状：CAPABILITIES 里配着 memory、向量库连不上 → 装配期降级；界面却把它渲染成
     "记忆未启用 + 这是配置状态而非故障"，用户于是去改一个本来就配好的开关。
     与上一条的**唯一**区别是 503 的 `code`（init_failed vs not_configured）——
     分流依据就是这个码，不是文案。 */
  const detail = 'memory capability 初始化失败：CAPABILITIES 里已登记且启用，但装配时出错。';
  let calls = 0;
  await routeApi(page, {
    memories: [SHORT],
    onMemoriesGet: (route) => {
      calls += 1;
      return route
        .fulfill({
          status: 503,
          body: JSON.stringify({ detail: { code: 'init_failed', message: detail } }),
          contentType: 'application/json',
        })
        .then(() => true);
    },
  });
  await page.goto('/');
  await openMemories(page);

  // 故障走错误条（能重试），不走降级态。
  await expect(panel(page).locator('.memory-error')).toContainText(detail);
  await expect(panel(page).locator('.memory-degraded')).toHaveCount(0);
  await expect(panel(page).locator('.memory-empty')).toHaveCount(0);

  // **真的点一次**（而不是只断言按钮在）：依赖没修好时重试必然还是 503——这才是要锁的
  // 语义，失败**不许被界面吞掉**（请求真的发出去了、错误条还在、空态不出来）。
  const before = calls;
  await panel(page).getByRole('button', { name: '重试' }).click();
  await expect(panel(page).locator('.memory-error')).toContainText(detail);
  expect(calls).toBeGreaterThan(before);
  await expect(panel(page).locator('.memory-empty')).toHaveCount(0);
});

test('AC4：真的没有记忆 → "还没有记忆"（与降级/读取失败都区分开）', async ({ page }) => {
  await routeApi(page, { memories: [] });
  await page.goto('/');
  await openMemories(page);
  await expect(panel(page).locator('.memory-empty')).toContainText('还没有记忆');
  await expect(panel(page).locator('.memory-degraded')).toHaveCount(0);
});

test('AC4：读取失败（500）→ 错误条 + 重试可恢复；不得显示成空态', async ({ page }) => {
  // 失败保持到本测试显式关掉（不是"只失败一次"）：dev 下 StrictMode 会把挂载
  // effect 跑两遍，"计数到 1"的写法会让第二个请求立刻把错误覆盖成成功列表。
  let fail = true;
  await routeApi(page, {
    memories: [SHORT],
    onMemoriesGet: (route) => {
      if (!fail) return false;
      return route
        .fulfill({ status: 500, body: '{"detail":"boom"}', contentType: 'application/json' })
        .then(() => true);
    },
  });
  await page.goto('/');
  await openMemories(page);
  await expect(panel(page).locator('.memory-error')).toContainText('boom');
  // 真故障**不得**伪装成"没有记忆"（零伪造），也不是配置降级。
  await expect(panel(page).locator('.memory-empty')).toHaveCount(0);
  await expect(panel(page).locator('.memory-degraded')).toHaveCount(0);

  fail = false; // 服务恢复
  await panel(page).getByRole('button', { name: '重试' }).click();
  await expect(row(page, '不要客套话')).toBeVisible();
  await expect(panel(page).locator('.memory-error')).toHaveCount(0);
});

test('入口：命令面板「管理记忆」也能打开（顶栏按钮之外的第二入口）', async ({ page }) => {
  await routeApi(page, { memories: [SHORT] });
  await page.goto('/');

  await page.keyboard.press('Control+k');
  await page.locator('.palette-input').fill('管理记忆');
  await page.getByRole('option', { name: '管理记忆' }).click();

  await expect(panel(page)).toBeVisible();
  await expect(row(page, '不要客套话')).toBeVisible();

  // Esc 关闭（Radix Dialog 语义）：管理面不该只能靠按钮退出。
  await page.keyboard.press('Escape');
  await expect(panel(page)).toBeHidden();
  await expect(page.locator('#composer-input')).toBeFocused();
});

test('command palette: closing persistent approval rules returns focus to its opener', async ({ page }) => {
  await routeApi(page, { sessions: [] });
  await page.route('**/api/approve-policy/rules', (route) =>
    route.fulfill({ status: 200, body: '[]', contentType: 'application/json' }),
  );
  await page.goto('/');

  const opener = page.locator('.appbar-more-trigger');
  await opener.focus();
  await expect(opener).toBeFocused();
  await page.keyboard.press('Control+k');
  await page.locator('.palette-input').fill('approval');
  await page.getByRole('option').click();

  const dialog = page.locator('.approve-policy-dialog');
  await expect(dialog).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(dialog).toBeHidden();
  await expect(opener).toBeFocused();
});

test('focus: selecting an already open panel does not leak its opener to the next panel', async ({
  page,
}) => {
  await routeApi(page, { memories: [SHORT], sessions: [] });
  await page.route('**/api/approve-policy/rules', (route) =>
    route.fulfill({ status: 200, body: '[]', contentType: 'application/json' }),
  );
  await page.goto('/');

  await page.keyboard.press('Control+k');
  await page.locator('.palette-input').fill('memory');
  await page.getByRole('option').click();
  await expect(panel(page)).toBeVisible();

  // Running the same command again does not reopen the mounted panel or start a new focus lifecycle.
  // #1706：这里曾是 `click({ force: true })`——它把点击派发给盖在上面的记忆面板头部，
  // 命令面板根本不关，`force` 掩盖了「用户点不到」。现在命令面板层级高于面板层族，
  // 真实点击必须能命中并关掉它。层级修复的完整关闭路径见四条用例：
  // `#1706 AC1：记忆面板打开时命令面板在上…`（真实点击）、`#1706 AC1②…`（Esc）、
  // `#1706 AC1③…`（遮罩）、`#1706 AC1：键盘 Enter…`（Enter）。
  await page.keyboard.press('Control+k');
  await page.locator('.palette-input').fill('memory');
  await page.locator('.palette-item').click();
  await expect(panel(page)).toBeVisible();
  await expect(page.locator('.palette-input')).toHaveCount(0);

  await closeMemories(page);
  const opener = page.locator('.appbar-more-trigger');
  await opener.click();
  await page
    .getByRole('menuitem')
    .filter({ has: page.locator('svg.lucide-shield-check') })
    .click();

  const dialog = page.locator('.approve-policy-dialog');
  await expect(dialog).toBeVisible();
  await page.keyboard.press('Escape');
  await expect(dialog).toBeHidden();
  await expect(opener).toBeFocused();
});

/** **缺陷时序**：命令面板 → 选「管理记忆」（面板打开、命令面板进入 exit 动画）→
 *  **不等**，立即 Ctrl+K 再开命令面板。
 *
 *  为什么必须这样开：#1706 的缺陷只在「命令面板已经挂载过、关闭动画 `--dur-out`
 *  （150ms）没走完又打开」时出现——那时 Radix `Presence` 复用旧节点，命令面板的
 *  portal 仍排在记忆面板**之前**（DOM 顺序），图层栈也停在旧位置。若改用顶栏菜单
 *  开面板（`openMemories`），命令面板是**首次**挂载、必然 append 到 body 末尾，天然在
 *  面板之上——那种写法在修复前也能通过，判别力为零。
 *
 *  同理**不许**在两次 Ctrl+K 之间加等待：等到 >150ms 旧节点已卸载，缺陷窗口就没了。 */
async function openPaletteOverMemoriesFast(page: Page): Promise<void> {
  await page.keyboard.press('Control+k');
  await page.locator('.palette-input').fill('memory');
  await page.getByRole('option', { name: '管理记忆' }).click();
  await expect(panel(page)).toBeVisible();
  await page.keyboard.press('Control+k');
  await page.locator('.palette-input').fill('memory');
  await expect(page.locator('.palette-item')).toHaveCount(1);
}

test('#1706 AC1：记忆面板打开时命令面板在上（真实点击命中命令项，不是被面板接走）', async ({
  page,
}) => {
  await routeApi(page, { memories: [SHORT], sessions: [] });
  await page.goto('/');
  // 缺陷时序：下面的「层级 / 命中」断言只有在命令面板复用旧 portal 节点时才有判别力。
  await openPaletteOverMemoriesFast(page);

  // 机械判据：命令项中心的顶层元素必须属于命令面板（修复前是 `.project-dialog-head`，
  // 即记忆面板头部）。层级自下而上为 面板 51 < 遮罩 52 < 内容 53，保持「内容 > 遮罩」。
  const probe = await page.evaluate(() => {
    const item = document.querySelector('.palette-item') as HTMLElement;
    const r = item.getBoundingClientRect();
    const top = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2) as HTMLElement | null;
    // 用 null 而不是 `!` 取层级：修复前这些修饰类**不存在**，`!` 会让断言红在
    // `getComputedStyle(null)` 的 TypeError 上，而不是红在「命中判定」这条真正的缺陷证据上。
    const z = (sel: string) => {
      const el = document.querySelector(sel);
      return el ? getComputedStyle(el).zIndex : null;
    };
    return {
      insidePalette: top?.closest('.palette-content') !== null && top?.closest('.palette-content') !== undefined,
      topClass: top?.className ?? null,
      // 记忆面板的遮罩也带裸 `.palette-overlay`（50）——必须取命令面板自己那份（修饰类），
      // 否则断言的「内容 > 遮罩」可能比的是记忆面板的遮罩，测不到 52/53 配对。
      contentZ: z('.palette-content-raised'),
      overlayZ: z('.palette-overlay-raised'),
      panelZ: z('.memory-panel'),
    };
  });
  // 先断言缺陷证据（命中到记忆面板头部 = 用户点不到），再断言层级数值。
  expect(probe.topClass).not.toContain('project-dialog');
  expect(probe.insidePalette).toBe(true);
  expect(probe.contentZ).not.toBeNull();
  expect(probe.overlayZ).not.toBeNull();
  expect(Number(probe.contentZ)).toBeGreaterThan(Number(probe.panelZ));
  expect(Number(probe.contentZ)).toBeGreaterThan(Number(probe.overlayZ));
  // 遮罩也确实压过面板层族（AC4② 的「抬遮罩」姿态）——否则面板区内的点会落到记忆面板上。
  expect(Number(probe.overlayZ)).toBeGreaterThan(Number(probe.panelZ));

  // 真实点击（不加 force）：命令面板关闭，记忆面板保持可见。
  await page.locator('.palette-item').click();
  await expect(page.locator('.palette-input')).toHaveCount(0);
  await expect(panel(page)).toBeVisible();
  await expect(row(page, '不要客套话')).toBeVisible();
});

test('#1706 AC1②：记忆面板打开时 Esc 关闭命令面板，记忆面板保持打开', async ({ page }) => {
  await routeApi(page, { memories: [SHORT], sessions: [] });
  await page.goto('/');
  await openPaletteOverMemoriesFast(page);

  await page.keyboard.press('Escape');
  await expect(page.locator('.palette-input')).toHaveCount(0);
  await expect(panel(page)).toBeVisible();
  await expect(row(page, '不要客套话')).toBeVisible();
});

test('#1706 AC1③：点击命令面板遮罩关闭它，记忆面板不受影响', async ({ page }) => {
  await routeApi(page, { memories: [SHORT], sessions: [] });
  await page.goto('/');
  await openPaletteOverMemoriesFast(page);

  // 姿态随 AC4② 的裁决：遮罩与内容一起抬到 52/53。判定点从遮罩矩形现算（左下角内侧），
  // 不用固定 (8,8)：`.skip-links` 钉在 top:8px; left:8px 且 z-index 1000，那个像素命中谁
  // 取决于它的排版状态，CI 里因此脆红过一次。点之前先断言这里确实是遮罩。
  const { x, y, occupant } = await page.evaluate(() => {
    const overlay = document.querySelector('.palette-overlay-raised');
    if (overlay === null) return { x: -1, y: -1, occupant: 'null（找不到 .palette-overlay-raised）' };
    const r = overlay.getBoundingClientRect();
    const px = r.left + 16;
    const py = r.bottom - 16;
    const el = document.elementFromPoint(px, py);
    return {
      x: px,
      y: py,
      occupant:
        el === null ? 'null' : `${el.tagName}.${String(el.className).split(' ').filter(Boolean).join('.')}`,
    };
  });
  expect(occupant, `该点 (${x}, ${y}) 被 ${occupant} 占据，不是命令面板遮罩`).toContain('palette-overlay');
  await page.mouse.click(x, y);
  await expect(page.locator('.palette-input')).toHaveCount(0);
  await expect(panel(page)).toBeVisible();
  // 命令面板的遮罩已卸载 ⇒ 记忆面板不再被压暗，其头部重新是顶层元素。
  const hit = await page.evaluate(() => {
    const head = document.querySelector('.memory-panel .project-dialog-head') as HTMLElement;
    const r = head.getBoundingClientRect();
    const top = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2) as HTMLElement | null;
    return top !== null && (top === head || head.contains(top));
  });
  expect(hit).toBe(true);
});

test('#1706 AC1：键盘 Enter 选中命令项也会关闭命令面板', async ({ page }) => {
  await routeApi(page, { memories: [SHORT], sessions: [] });
  await page.goto('/');
  await openPaletteOverMemoriesFast(page);

  await page.keyboard.press('Enter');
  await expect(page.locator('.palette-input')).toHaveCount(0);
  await expect(panel(page)).toBeVisible();
});

/* AC4③ 同层族回归（recovery-list-panel）。
 *
 * 恢复列表**没有**命令面板入口（`paletteItems` 里没有 recovery，App 也没传回调），所以这里
 * 用同一层族里**有**入口的 `.approve-policy-dialog`（`ApprovePolicyPanel` 的 Content 同样是
 * `project-dialog approve-policy-dialog`，走 `.project-dialog` 组的 fixed/z-index 51）走
 * 完整的缺陷时序。`.recovery-list-panel` 与它共用同一组选择器（app.css 的 `.project-dialog`
 * 组），层级行为由同一次抬升覆盖，故用不着再逐面板复验。 */
test('#1706 AC4③ 同层族回归：project-dialog 层族面板打开时 Ctrl+K 可点可关', async ({
  page,
}) => {
  await routeApi(page, { memories: [SHORT], sessions: [] });
  await page.route('**/api/approve-policy/rules', (route) =>
    route.fulfill({ status: 200, body: '[]', contentType: 'application/json' }),
  );
  await page.goto('/');

  // 缺陷时序：命令面板 → 选「管理持久审批规则」（面板打开、命令面板进入 exit 动画）
  // → 不等 → 立即 Ctrl+K 再开。与 `openPaletteOverMemoriesFast` 同形。
  await page.keyboard.press('Control+k');
  await page.locator('.palette-input').fill('approval');
  await page.getByRole('option', { name: '管理持久审批规则' }).click();
  const dialog = page.locator('.approve-policy-dialog');
  await expect(dialog).toBeVisible();

  await page.keyboard.press('Control+k');
  await page.locator('.palette-input').fill('切换主题');
  const item = page.locator('.palette-item', { hasText: '切换主题' });
  await expect(item).toHaveCount(1);
  const topClass = await item.evaluate((el) => {
    const r = el.getBoundingClientRect();
    const top = document.elementFromPoint(r.x + r.width / 2, r.y + r.height / 2) as HTMLElement | null;
    return top?.className ?? null;
  });
  expect(topClass).toContain('palette-item');

  await item.click();
  await expect(page.locator('.palette-input')).toHaveCount(0);
  await expect(dialog).toBeVisible();
});


test('focus: body focus on a non-chat tab falls back to a visible app control', async ({ page }) => {
  await routeApi(page, { memories: [SHORT], sessions: [] });
  await page.route('**/api/approve-policy/rules', (route) =>
    route.fulfill({ status: 200, body: '[]', contentType: 'application/json' }),
  );
  await page.goto('/');
  await page.getByRole('tab').nth(1).click();
  await expect(page.locator('#workspace-panel-changes')).toBeVisible();
  await expect(page.locator('#composer-input')).toBeHidden();

  const opener = page.locator('.appbar-more-trigger');
  for (const [keyword, selector] of [
    ['memory', '.memory-panel'],
    ['approval', '.approve-policy-dialog'],
  ]) {
    await page.evaluate(() => (document.activeElement as HTMLElement | null)?.blur());
    await expect.poll(() => page.evaluate(() => document.activeElement?.tagName)).toBe('BODY');
    await page.keyboard.press('Control+k');
    await page.locator('.palette-input').fill(keyword);
    await page.locator('.palette-item').click();

    const dialog = page.locator(selector);
    await expect(dialog).toBeVisible();
    await page.keyboard.press('Escape');
    await expect(dialog).toBeHidden();
    await expect(opener).toBeFocused();
  }
});

test('focus: body focus skips a disabled composer when choosing a palette return target', async ({
  page,
}) => {
  await routeApi(page, { memories: [SHORT], sessions: [] });
  await page.goto('/');

  const composer = page.locator('#composer-input');
  await expect(composer).toBeVisible();
  // Simulate the native disabled state used while approval/decision input locks the composer.
  await composer.evaluate((element) => {
    (element as HTMLTextAreaElement).disabled = true;
  });
  await expect(composer).toBeDisabled();
  await page.evaluate(() => (document.activeElement as HTMLElement | null)?.blur());
  await expect.poll(() => page.evaluate(() => document.activeElement?.tagName)).toBe('BODY');

  await page.keyboard.press('Control+k');
  await page.locator('.palette-input').fill('memory');
  await page.getByRole('option').click();
  await expect(panel(page)).toBeVisible();

  await page.keyboard.press('Escape');
  await expect(panel(page)).toBeHidden();
  await expect(page.locator('.appbar-more-trigger')).toBeFocused();
});

test('focus: a composer disabled while a palette panel is open falls back to the toolbar', async ({
  page,
}) => {
  await routeApi(page, { memories: [SHORT], sessions: [] });
  await page.route('**/api/approve-policy/rules', (route) =>
    route.fulfill({ status: 200, body: '[]', contentType: 'application/json' }),
  );
  await page.goto('/');

  const composer = page.locator('#composer-input');
  const opener = page.locator('.appbar-more-trigger');
  for (const [keyword, selector] of [
    ['memory', '.memory-panel'],
    ['approval', '.approve-policy-dialog'],
  ]) {
    await composer.evaluate((element) => {
      (element as HTMLTextAreaElement).disabled = false;
    });
    await composer.focus();
    await expect(composer).toBeFocused();
    await page.keyboard.press('Control+k');
    await page.locator('.palette-input').fill(keyword);
    await page.getByRole('option').click();

    const dialog = page.locator(selector);
    await expect(dialog).toBeVisible();
    await composer.evaluate((element) => {
      (element as HTMLTextAreaElement).disabled = true;
    });
    await expect(composer).toBeDisabled();

    await page.keyboard.press('Escape');
    await expect(dialog).toBeHidden();
    await expect(opener).toBeFocused();
  }
});
