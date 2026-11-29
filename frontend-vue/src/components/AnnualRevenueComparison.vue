<script setup lang="ts">
import { computed, ref, watch } from 'vue';
import { apiClient } from '@/api/client';
import type { RevenueComparison } from '@/api/annualReports';
import LoadingState from '@/components/LoadingState.vue';
import StatusBanner from '@/components/StatusBanner.vue';
import { toFriendlyError } from '@/utils/error';

const props = defineProps<{ symbols: string[] }>();
const result = ref<RevenueComparison | null>(null);
const year = defineModel<number>('year');
const error = ref('');
const retry = ref(0);
const rows = computed(() => result.value?.companies.map(company => ({
  ...company, filing: company.reports.find(r => r.year === year.value),
})) ?? []);
const money = new Intl.NumberFormat('zh-CN', { maximumFractionDigits: 2, minimumFractionDigits: 2 });

watch([() => props.symbols, retry], async ([symbols], _, onCleanup) => {
  const controller = new AbortController();
  onCleanup(() => controller.abort());
  result.value = null;
  error.value = '';
  try {
    const data = await apiClient.compareAnnualRevenue(symbols, controller.signal);
    if (controller.signal.aborted) return;
    if (!data.years.includes(year.value ?? -1)) year.value = data.years[0];
    result.value = data;
  } catch (err) {
    if (!controller.signal.aborted) error.value = toFriendlyError(err, '年报对比暂时无法加载');
  }
}, { immediate: true });
</script>

<template>
  <section
    aria-label="年度营业收入对比"
    class="comparison"
  >
    <div class="heading">
      <h3>年度营业收入对比</h3>
      <label v-if="result?.years.length">
        会计年度
        <select v-model.number="year">
          <option
            v-for="available in result.years"
            :key="available"
            :value="available"
          >{{ available }}</option>
        </select>
      </label>
    </div>
    <StatusBanner
      v-if="error"
      variant="error"
      :message="error"
      action-label="重试"
      @action="retry++"
    />
    <LoadingState
      v-else-if="!result"
      label="正在读取所选公司的年报…"
      compact
    />
    <p v-else-if="!result.years.length">
      资料库尚未收录所选公司的年报。
    </p>
    <template v-else>
      <div class="table-wrap">
        <table>
          <caption>{{ year }} 年营业收入对比 · 人民币元</caption>
          <thead>
            <tr>
              <th scope="col">
                公司
              </th>
              <th scope="col">
                {{ year }} 年收入
              </th>
              <th scope="col">
                上年同期收入
              </th>
              <th scope="col">
                同比
              </th>
              <th scope="col">
                较首家公司（百分点）
              </th>
              <th scope="col">
                年报原表
              </th>
            </tr>
          </thead>
          <tbody>
            <tr
              v-for="(row, i) in rows"
              :key="row.symbol"
            >
              <th scope="row">
                <RouterLink :to="{ name: 'symbol-dossier', params: { symbol: row.symbol } }">
                  {{ row.name || row.symbol }}
                </RouterLink>
                <small v-if="i === 0">比较基准</small>
              </th>
              <template v-if="row.filing">
                <td>{{ money.format(Number(row.filing.revenue.current)) }}</td>
                <td>{{ money.format(Number(row.filing.revenue.prior)) }}<small v-if="row.filing.revenue.restated">调整后</small></td>
                <td>{{ row.filing.revenue.growth_pct == null ? '—' : row.filing.revenue.growth_pct.toFixed(2) + '%' }}</td>
                <td>{{ row.filing.gap_pp == null ? '—' : row.filing.gap_pp.toFixed(2) }}</td>
                <td>
                  <a
                    :href="row.filing.url + '#page=' + row.filing.revenue.page"
                    target="_blank"
                    rel="noopener noreferrer"
                  >PDF 第 {{ row.filing.revenue.page }} 页</a>
                </td>
              </template>
              <td
                v-else
                colspan="5"
              >
                未收录该年度年报
              </td>
            </tr>
          </tbody>
        </table>
      </div>
      <p>差值按各公司披露的本期、上期收入算出同比，再减去首家公司的同比。缺少同比时以“—”显示。</p>
    </template>
  </section>
</template>

<style scoped>
.comparison { display: grid; gap: 12px; min-width: 0; }
.heading { display: flex; gap: 12px; align-items: baseline; flex-wrap: wrap; }
h3, p { margin: 0; }
p, small, caption { color: var(--fin-muted); }
.heading label, p, caption { font-size: 13px; }
select { background: var(--fin-card-inset); color: var(--fin-text); padding: 4px 8px; border-radius: 6px; }
.table-wrap { min-width: 0; overflow-x: auto; }
table { width: 100%; border-collapse: collapse; font-variant-numeric: tabular-nums; }
caption { text-align: left; padding-bottom: 6px; }
th, td { text-align: right; white-space: nowrap; padding: 8px; border-bottom: 1px solid var(--fin-border); }
th:first-child, td[colspan] { text-align: left; }
small { display: block; font-weight: normal; }
a { color: var(--fin-primary); }
</style>
