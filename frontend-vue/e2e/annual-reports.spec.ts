import { expect, test } from '@playwright/test';

test.beforeEach(async ({ page, request }) => {
  await page.addInitScript(() => {
    localStorage.setItem('finsight-access-token', 'local-e2e-token');
    localStorage.setItem('finsight-user-id', 'annual-report-reader');
  });
  await page.route(url => url.pathname.startsWith('/api/'), async route => {
    const url = new URL(route.request().url());
    const path = url.pathname;
    const json = (data: unknown) => route.fulfill({ json: data });
    if (path.startsWith('/api/annual-reports')) {
      // 设置地址时使用本地真实 FastAPI，纯前端 CI 使用同一披露样本。
      const backend = process.env.ANNUAL_REPORT_TEST_API;
      if (backend) {
        const authorization = await route.request().headerValue('authorization');
        const response = await request.get(backend + path + url.search, {
          headers: authorization ? { Authorization: authorization } : {},
        });
        return route.fulfill({ response });
      }
      const company = { symbol: '600519.SS', name: '贵州茅台' };
      const pdf = 'https://static.cninfo.com.cn/finalpage/2026-04-17/1225114741.PDF';
      const report = {
        year: 2025, published: '2026-04-17', title: '贵州茅台2025年年度报告', url: pdf, page_count: 143,
        revenue: { page: 6, current: '168838102514.79', prior: '170899152276.34', restated: false, growth_pct: -1.21 },
      };
      const peer = { symbol: '603288.SS', name: '海天味业' };
      if (path === '/api/annual-reports') return json([company, peer].map(c => ({ ...c, years: [2025, 2024] })));
      if (path === '/api/annual-reports/search') {
        const hits = [
          { ...company, year: 2025, page: 12, published: report.published, url: pdf + '#page=12', text: '研发投入合计 803,132,232.31' },
          { ...peer, year: 2025, page: 34, published: '2026-03-27', url: 'https://static.cninfo.com.cn/finalpage/2026-03-27/1225038237.PDF#page=34', text: '研发投入合计 914,986,298.30' },
          { ...company, year: 2024, page: 11, published: '2025-04-03', url: 'https://static.cninfo.com.cn/finalpage/2025-04-03/1222993920.PDF#page=11', text: '研发投入合计 695,376,735.81' },
          { ...peer, year: 2024, page: 20, published: '2025-04-03', url: 'https://static.cninfo.com.cn/finalpage/2025-04-03/1222994233.PDF#page=20', text: '研发投入合计 839,532,121.05' },
        ];
        const symbol = url.searchParams.get('symbol');
        const year = url.searchParams.get('year');
        const requestedPage = Number(url.searchParams.get('page') || 1);
        const filtered = hits.filter(h => (!symbol || h.symbol === symbol) && (!year || h.year === Number(year)));
        // 宽泛查询时，前五条被其它相关页占据，示例证据出现在下一页。
        if (url.searchParams.get('q') === '研发投入' && year === '2025' && !symbol) {
          const firstPage = [[peer, hits[1].url, 34], ...[82, 81, 61].map(page => [
            { symbol: '600276.SS', name: '恒瑞医药' },
            'https://static.cninfo.com.cn/finalpage/2026-03-26/1225032585.PDF', page,
          ] as const), [{ symbol: '600600.SS', name: '青岛啤酒' },
            'https://static.cninfo.com.cn/finalpage/2026-03-27/1225036286.PDF', 14]] as const;
          const items = firstPage.map(([stock, source, page]) => ({
            ...stock, year: 2025, page, published: new URL(source).pathname.split('/')[2],
            url: source.split('#')[0] + '#page=' + page, text: '研发投入',
          }));
          return json({ items: requestedPage === 1 ? items : [hits[0]], page: requestedPage, has_next: requestedPage === 1 });
        }
        return json({ items: filtered, page: requestedPage, has_next: false });
      }
      if (path.endsWith('/compare')) {
        const revenue = { current: '28873380466.76', prior: '26904508894.01', restated: true, page: 8, growth_pct: 7.32 };
        return json({ years: [2025, 2024], companies: [
          { ...company, reports: [{ ...report, gap_pp: 0 }, {
            ...report, year: 2024, revenue: { ...report.revenue, current: '170899152276.34', prior: '147693604994.14', growth_pct: 15.71 }, gap_pp: 0,
          }] },
          { ...peer, reports: [{ ...report, url: 'https://static.cninfo.com.cn/finalpage/2026-03-27/1225038237.PDF', revenue, gap_pp: 8.53 }, {
            ...report, year: 2024, revenue: { current: '26900977516.70', prior: '24559312356.59', restated: false, page: 7, growth_pct: 9.53 }, gap_pp: -6.18,
          }] },
        ] });
      }
      if (path.endsWith('/search')) return json({ items: url.searchParams.get('end') ? [] : [{
        ...report, page: 6, url: pdf + '#page=6', text: '营业收入 168,838,102,514.79',
      }] });
      return json({ ...company, reports: [report], price_source: 'https://web.ifzq.gtimg.cn/',
        prices: [{ date: '2026-07-01', close: 1193.01, ma20: null },
          { date: '2026-11-27', close: 1472.36, ma20: 1450.889 }] });
    }
    if (path === '/api/me') return json({ user_id: 'annual-report-reader', auth_type: 'token' });
    if (path.endsWith('/run')) return json({ success: true, market: 'US', items: [] });
    return json({ items: [], notes: [], events: [], top_issues: [], summary: {}, data: {} });
  });
});

test('从股票发现检索年报并核对原表与历史均线', async ({ page }) => {
  await page.goto('/stocks', { waitUntil: 'domcontentloaded' });
  await page.getByPlaceholder('代码、名称、行业').fill('茅台');
  await page.getByRole('link', { name: '贵州茅台 · 600519' }).click();
  const panel = page.getByRole('region', { name: '个股年报检索与分析' });
  await expect(panel.getByText('-1.21%', { exact: true })).toBeVisible();
  await expect(panel.getByText('1450.8890 元', { exact: true })).toBeVisible();
  await panel.getByRole('combobox', { name: '交易日', exact: true }).selectOption('0');
  await expect(panel.getByText('样本不足 20 个交易日')).toBeVisible();
  await panel.getByLabel('年报关键词').fill('2025年主要会计数据中的营业收入');
  await panel.getByRole('button', { name: '检索原文' }).click();
  const evidence = panel.getByRole('list').getByRole('listitem').filter({ has: page.getByRole('link', { name: /PDF 第 6 页$/ }) });
  await expect(evidence).toContainText('168,838,102,514.79');
  await expect(evidence.getByRole('link')).toHaveAttribute('href', /1225114741\.PDF#page=6$/);
  await panel.getByLabel('披露结束日期').fill('2024-12-31');
  await panel.getByRole('button', { name: '检索原文' }).click();
  await expect(panel.getByRole('status')).toHaveText('当前关键词和披露日期范围内没有结果。');
});

test('对比篮子按会计年度对齐营收、重述口径和基准差值', async ({ page }) => {
  await page.goto('/stocks', { waitUntil: 'domcontentloaded' });
  await page.getByRole('button', { name: '将贵州茅台加入对比' }).click();
  const basket = page.getByRole('region', { name: '对比篮子', exact: true });
  await expect(basket.getByText('再选择一家公司即可比较同一年度的营业收入。')).toBeVisible();
  await page.getByRole('button', { name: '将海天味业加入对比' }).click();
  const comparison = basket.getByRole('region', { name: '年度营业收入对比' });
  const row = comparison.getByRole('row', { name: /海天味业/ });
  await expect(row.getByRole('cell', { name: '8.53', exact: true })).toBeVisible();
  await expect(row).toContainText('26,904,508,894.01');
  await expect(row).toContainText('调整后');
  await expect(row.getByRole('link', { name: 'PDF 第 8 页' })).toHaveAttribute('href', /1225038237\.PDF#page=8$/);
  await comparison.getByRole('combobox', { name: '会计年度' }).selectOption('2024');
  await expect(row.getByRole('cell', { name: '-6.18', exact: true })).toBeVisible();
  await expect(row).not.toContainText('调整后');
  await basket.getByRole('button', { name: '移除贵州茅台' }).click();
  await expect(comparison).toHaveCount(0);
  await expect(page.getByRole('button', { name: '将贵州茅台加入对比' })).toBeEnabled();
});

test('从跨公司研发证据页筛选公司并加入营收对比', async ({ page }) => {
  await page.goto('/stocks', { waitUntil: 'domcontentloaded' });
  const search = page.getByRole('region', { name: '跨公司年报检索' });
  await search.getByRole('textbox', { name: '年报关键词' }).fill('研发投入合计');
  await search.getByRole('combobox', { name: '会计年度' }).selectOption('2024');
  await search.getByRole('button', { name: '检索年报' }).click();
  const hit = search.getByRole('link', { name: '贵州茅台 · 2024 年报 · PDF 第 11 页' });
  await expect(hit).toHaveAttribute('href', /1222993920\.PDF#page=11$/);
  await search.getByRole('button', { name: '将贵州茅台加入营收对比' }).first().click();
  await search.getByRole('combobox', { name: '公司', exact: true }).selectOption('603288.SS');
  await expect(hit).toHaveCount(0);
  await search.getByRole('button', { name: '检索年报' }).click();
  await expect(search.getByRole('link', { name: '海天味业 · 2024 年报 · PDF 第 20 页' })).toBeVisible();
  await expect(hit).toHaveCount(0);
  await search.getByRole('button', { name: '将海天味业加入营收对比' }).first().click();
  const comparison = page.getByRole('region', { name: '年度营业收入对比' });
  await expect(comparison.getByRole('combobox')).toHaveValue('2024');
  await expect(comparison.getByRole('row', { name: /海天味业/ }).getByRole('cell', { name: '-6.18', exact: true })).toBeVisible();
});

test('跨公司检索可翻到前五条之外的证据，修改查询返回第一页', async ({ page }) => {
  await page.goto('/stocks', { waitUntil: 'domcontentloaded' });
  const search = page.getByRole('region', { name: '跨公司年报检索' });
  const keyword = search.getByRole('textbox', { name: '年报关键词' });
  const submit = search.getByRole('button', { name: '检索年报' });
  const previous = search.getByRole('button', { name: '上一页' });
  const next = search.getByRole('button', { name: '下一页' });
  const pageLabel = search.getByRole('status');
  const evidence = search.getByRole('link', { name: '贵州茅台 · 2025 年报 · PDF 第 12 页' });
  await keyword.fill('研发投入');
  await search.getByRole('combobox', { name: '会计年度' }).selectOption('2025');
  await submit.click();
  await expect(previous).toBeDisabled();
  await expect(evidence).toHaveCount(0);
  await next.click();
  await expect(pageLabel).toHaveText(/第 2 页/);
  await expect(pageLabel).toBeFocused();
  await expect(evidence).toHaveAttribute('href', /1225114741\.PDF#page=12$/);
  await previous.click();
  await expect(pageLabel).toHaveText(/第 1 页/);
  await expect(evidence).toHaveCount(0);
  await next.click();
  await expect(evidence).toBeVisible();
  await keyword.fill('研发投入合计');
  await expect(evidence).toHaveCount(0);
  await submit.click();
  await expect(pageLabel).toHaveText(/第 1 页/);
  await expect(evidence).toBeVisible();
});
