<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue';
import VChart from 'vue-echarts';
import { use } from 'echarts/core';
import { LineChart } from 'echarts/charts';
import { GridComponent, LegendComponent, TooltipComponent } from 'echarts/components';
import { CanvasRenderer } from 'echarts/renderers';
import { apiClient } from '@/api/client';
import type { FilingHit, FilingOverview } from '@/api/annualReports';

use([LineChart, GridComponent, LegendComponent, TooltipComponent, CanvasRenderer]);
const props = defineProps<{ symbol: string }>();
const emit = defineEmits<{ resolved: [symbol: string] }>();
const overview = ref<FilingOverview | null>(null);
const error = ref('');
const missing = ref(false);
const year = ref(0);
const dayIndex = ref(0);
const query = ref('');
const method = ref<'keyword' | 'hybrid'>('keyword');
const start = ref('');
const end = ref('');
const hits = ref<FilingHit[] | null>(null);
const searching = ref(false);
const searchError = ref('');
const lifetime = new AbortController();
let request: AbortController | undefined;
const filing = computed(() => overview.value?.reports.find(item => item.year === year.value));
const selectedDay = computed(() => overview.value?.prices[dayIndex.value]);
const windowDays = computed(() => overview.value?.prices.slice(Math.max(0, dayIndex.value - 19), dayIndex.value + 1) ?? []);
const formatMoney = new Intl.NumberFormat('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
const chart = computed(() => {
  const prices = overview.value?.prices ?? [];
  return {
    animation: false,
    tooltip: { trigger: 'axis' },
    legend: { data: ['收盘价', 'MA20'], textStyle: { color: '#83909f' } },
    grid: { top: 35, right: 18, left: 54, bottom: 25 },
    xAxis: { type: 'category', data: prices.map(p => p.date) },
    yAxis: { type: 'value', scale: true },
    series: [
      { name: '收盘价', type: 'line', showSymbol: false, data: prices.map(p => p.close) },
      { name: 'MA20', type: 'line', showSymbol: false, data: prices.map(p => p.ma20) },
    ],
  };
});

async function load() {
  error.value = '';
  try {
    const data = await apiClient.getAnnualReports(props.symbol, lifetime.signal);
    if (lifetime.signal.aborted) return;
    overview.value = data;
    year.value = data.reports[0]?.year ?? 0;
    dayIndex.value = data.prices.length - 1;
    if (data.symbol !== props.symbol) emit('resolved', data.symbol);
  } catch (err) {
    if (lifetime.signal.aborted) return;
    if ((err as { response?: { status: number } }).response?.status === 404) missing.value = true;
    else error.value = '年报资料暂时无法加载';
  }
}

async function search() {
  request?.abort();
  const current = new AbortController();
  request = current;
  searchError.value = '';
  hits.value = null;
  searching.value = true;
  try {
    if (start.value && end.value && start.value > end.value) {
      searchError.value = '披露开始日期应早于或等于结束日期';
      return;
    }
    const results = await apiClient.searchAnnualReports(props.symbol, {
      q: query.value.trim(), start: start.value || undefined, end: end.value || undefined, method: method.value,
    }, current.signal);
    if (!current.signal.aborted) hits.value = results;
  } catch {
    if (!current.signal.aborted) searchError.value = '原文检索失败，请重试';
  } finally {
    if (!current.signal.aborted) searching.value = false;
  }
}
onMounted(load);
onUnmounted(() => {
  lifetime.abort();
  request?.abort();
});
</script>

<template>
  <section
    v-if="!missing"
    class="filings page-card"
    aria-label="个股年报检索与分析"
  >
    <h2>{{ overview?.name }} 年报检索与分析</h2>
    <p
      v-if="error"
      role="alert"
    >
      {{ error }} <button @click="load">
        重新加载
      </button>
    </p>
    <p
      v-else-if="!overview"
      role="status"
    >
      正在加载年报资料…
    </p>
    <template v-else>
      <form
        class="controls"
        @submit.prevent="search"
      >
        <label>年报关键词<input
          v-model="query"
          required
          maxlength="160"
          placeholder="如：研发投入合计"
        ></label>
        <label>披露开始日期<input
          v-model="start"
          type="date"
        ></label>
        <label>披露结束日期<input
          v-model="end"
          type="date"
        ></label>
        <label>排序方式
          <select v-model="method">
            <option value="keyword">关键词 BM25</option>
            <option value="hybrid">关键词与向量融合</option>
          </select>
        </label>
        <button
          class="search-button"
          :disabled="!query.trim() || searching"
          type="submit"
        >
          {{ searching ? '检索中…' : '检索原文' }}
        </button>
      </form>
      <p
        v-if="searchError"
        role="alert"
      >
        {{ searchError }}
      </p>
      <p
        v-else-if="searching"
        role="status"
      >
        正在检索…
      </p>
      <p
        v-else-if="hits?.length === 0"
        role="status"
      >
        当前关键词和披露日期范围内没有结果。
      </p>
      <ol
        v-else-if="hits?.length"
        class="results"
        aria-label="年报原文检索结果"
      >
        <li
          v-for="hit in hits"
          :key="hit.url"
        >
          <a
            :href="hit.url"
            target="_blank"
            rel="noopener noreferrer"
          >{{ hit.title }} · PDF 第 {{ hit.page }} 页</a>
          <small>披露于 {{ hit.published }}</small>
          <p>{{ hit.text }}</p>
        </li>
      </ol>

      <div class="analysis">
        <article v-if="filing">
          <h3>营业收入同比</h3>
          <label>报告年度
            <select v-model.number="year">
              <option
                v-for="r in overview.reports"
                :key="r.year"
                :value="r.year"
              >{{ r.year }}</option>
            </select>
          </label>
          <strong class="value">{{ filing.revenue.growth_pct == null ? '上期为零' : filing.revenue.growth_pct.toFixed(2) + '%' }}</strong>
          <dl>
            <dt>{{ year }} 年收入</dt><dd>{{ formatMoney.format(Number(filing.revenue.current)) }} 元</dd>
            <dt>{{ year - 1 }} 年收入{{ filing.revenue.restated ? '（调整后）' : '' }}</dt><dd>{{ formatMoney.format(Number(filing.revenue.prior)) }} 元</dd>
          </dl>
          <p>（本期 − 上期）÷ 上期 × 100%</p>
          <a
            :href="filing.url + '#page=' + filing.revenue.page"
            target="_blank"
            rel="noopener noreferrer"
          >核对年报原表 · PDF 第 {{ filing.revenue.page }} 页</a>
          <small>巨潮资讯 · {{ filing.published }} 披露 · 全文 {{ filing.page_count }} 页</small>
        </article>
        <article v-if="selectedDay">
          <h3>收盘价与 20 日均线</h3>
          <label>交易日
            <select v-model.number="dayIndex">
              <option
                v-for="(point, i) in overview.prices"
                :key="point.date"
                :value="i"
              >{{ point.date }}</option>
            </select>
          </label>
          <dl>
            <dt>收盘价</dt><dd>{{ selectedDay.close.toFixed(2) }} 元</dd>
            <dt>MA20</dt><dd>{{ selectedDay.ma20 == null ? '样本不足 20 个交易日' : selectedDay.ma20.toFixed(4) + ' 元' }}</dd>
          </dl>
          <VChart
            class="chart"
            :option="chart"
            autoresize
            aria-label="未复权收盘价与 MA20 折线图"
          />
          <details>
            <summary>核对窗口内 {{ windowDays.length }} 个交易日收盘价</summary>
            <dl>
              <template
                v-for="p in windowDays"
                :key="p.date"
              >
                <dt>{{ p.date }}</dt><dd>{{ p.close.toFixed(2) }} 元</dd>
              </template>
            </dl>
          </details>
          <a
            :href="overview.price_source"
            target="_blank"
            rel="noopener noreferrer"
          >腾讯行情 · 未复权日线快照</a>
          <small>{{ overview.prices[0]?.date }} 至 {{ overview.prices[overview.prices.length - 1]?.date }}</small>
        </article>
      </div>
    </template>
  </section>
</template>

<style scoped>
.filings { display: grid; gap: 16px; padding: clamp(16px, 3vw, 28px); min-width: 0; }
h2, h3, p, dd { margin: 0; }
.controls, .analysis { display: flex; flex-wrap: wrap; gap: 12px; }
.controls { align-items: end; }
.controls label:first-child { flex: 1 1 210px; }
label, article { display: grid; gap: 6px; }
label, small, dt { color: var(--fin-muted); }
input, select, button { color: var(--fin-text); background: var(--fin-card-inset); border: 1px solid var(--fin-border); border-radius: 8px; padding: 8px; }
.search-button { background: var(--fin-primary); color: var(--fin-bg); cursor: pointer; }
.search-button:disabled { opacity: .6; }
article { align-content: start; flex: 1 1 265px; min-width: 0; padding: 16px; border: 1px solid var(--fin-border); border-radius: 12px; gap: 10px; }
article label { display: flex; align-items: center; gap: 10px; }
.value { font-size: 1.75rem; font-variant-numeric: tabular-nums; }
dl { display: grid; grid-template-columns: max-content 1fr; gap: 6px 12px; margin: 0; }
dd { font-variant-numeric: tabular-nums; overflow-wrap: anywhere; }
.chart { width: 100%; height: 170px; }
summary { cursor: pointer; }
.results { display: grid; gap: 10px; padding-inline-start: 1.5rem; margin: 0; }
.results p { white-space: pre-line; max-height: 9em; overflow: auto; overflow-wrap: anywhere; }
small { display: block; }
a { color: var(--fin-primary); }
</style>
