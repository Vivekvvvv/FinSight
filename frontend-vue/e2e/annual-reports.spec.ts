import { expect, test } from '@playwright/test';

test('从股票发现检索年报并核对原表与历史均线', async ({ page, request }) => {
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
      if (path === '/api/annual-reports') return json([company]);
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
