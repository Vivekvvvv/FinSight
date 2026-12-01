<script setup lang="ts">
import { computed, nextTick, onUnmounted, ref, watch } from 'vue';
import { apiClient } from '@/api/client';
import type { ReportCatalogEntry, ReportCompany, ReportSearchPage } from '@/api/annualReports';
import StatusBanner from '@/components/StatusBanner.vue';
import LoadingState from '@/components/LoadingState.vue';
import { toFriendlyError } from '@/utils/error';

const props = defineProps<{ companies: ReportCatalogEntry[]; selected: string[] }>();
const emit = defineEmits<{ compare: [company: ReportCompany, year: number] }>();
const query = ref('');
const symbol = ref('');
const year = ref<number | ''>('');
const years = computed(() => [...new Set(props.companies.flatMap(c => c.years ?? []))].sort((a, b) => b - a));
const results = ref<ReportSearchPage | null>(null);
const pageLabel = ref<HTMLElement | null>(null);
const loading = ref(false);
const error = ref('');
let requestedPage = 1;
let request: AbortController | undefined;

watch([query, symbol, year], () => {
  request?.abort();
  loading.value = false;
  error.value = '';
  results.value = null;
  requestedPage = 1;
});
onUnmounted(() => request?.abort());

async function search(page = 1) {
  const q = query.value.trim();
  if (!q) return;
  request?.abort();
  const current = new AbortController();
  request = current;
  requestedPage = page;
  loading.value = true;
  error.value = '';
  const changingPage = results.value != null && results.value.page !== page;
  if (!changingPage) results.value = null;
  try {
    const response = await apiClient.searchReportLibrary({
      q, symbol: symbol.value || undefined, year: year.value || undefined, page,
    }, current.signal);
    if (current.signal.aborted) return;
    results.value = response;
    if (changingPage) {
      await nextTick();
      if (!current.signal.aborted) pageLabel.value?.focus();
    }
  } catch (err) {
    if (!current.signal.aborted) error.value = toFriendlyError(err, '年报检索失败，请重试');
  } finally {
    if (!current.signal.aborted) loading.value = false;
  }
}
</script>

<template>
  <section
    class="archive-search page-card"
    aria-label="跨公司年报检索"
  >
    <h3>跨公司年报检索</h3>
    <form @submit.prevent="search()">
      <label>年报关键词<input
        v-model="query"
        required
        maxlength="160"
        placeholder="如：研发投入"
      ></label>
      <label>公司<select v-model="symbol">
        <option value="">全部公司</option>
        <option
          v-for="c in companies"
          :key="c.symbol"
          :value="c.symbol"
        >{{ c.name }}</option>
      </select></label>
      <label>会计年度<select v-model="year">
        <option value="">全部年度</option>
        <option
          v-for="y in years"
          :key="y"
          :value="y"
        >{{ y }}</option>
      </select></label>
      <button
        type="submit"
        :disabled="!query.trim() || loading"
      >
        检索年报
      </button>
    </form>
    <LoadingState
      v-if="loading && !results"
      label="正在检索年报…"
      compact
    />
    <StatusBanner
      v-if="error"
      :message="error"
      variant="error"
      action-label="重试"
      @action="search(requestedPage)"
    />
    <p
      v-if="results?.items.length === 0"
      role="status"
    >
      所选公司和年度内没有匹配的原文。
    </p>
    <div
      v-if="results?.items.length"
      :aria-busy="loading"
    >
      <p
        ref="pageLabel"
        class="page-label"
        role="status"
        tabindex="-1"
      >
        第 {{ results.page }} 页 · {{ results.items.length }} 条证据
      </p>
      <ol
        :start="(results.page - 1) * 5 + 1"
        aria-label="年报证据页"
      >
        <li
          v-for="hit in results.items"
          :key="hit.url"
        >
          <div class="hit-heading">
            <a
              :href="hit.url"
              target="_blank"
              rel="noopener noreferrer"
            >{{ hit.name }} · {{ hit.year }} 年报 · PDF 第 {{ hit.page }} 页</a>
            <small>披露于 {{ hit.published }}</small>
            <button
              type="button"
              :aria-label="`将${hit.name}加入营收对比`"
              :disabled="selected.includes(hit.symbol) || selected.length >= 4"
              @click="emit('compare', { symbol: hit.symbol, name: hit.name }, hit.year)"
            >
              {{ selected.includes(hit.symbol) ? '已加入' : '加入营收对比' }}
            </button>
          </div>
          <p class="excerpt">
            {{ hit.text }}
          </p>
        </li>
      </ol>
      <nav
        v-if="results.page > 1 || results.has_next"
        class="pager"
        aria-label="年报检索结果分页"
      >
        <button
          type="button"
          :disabled="loading || results.page === 1"
          @click="search(results.page - 1)"
        >
          上一页
        </button>
        <button
          type="button"
          :disabled="loading || !results.has_next"
          @click="search(results.page + 1)"
        >
          下一页
        </button>
      </nav>
    </div>
  </section>
</template>

<style scoped>
.archive-search { display: grid; gap: 12px; padding: 16px; min-width: 0; }
h3, p, ol { margin: 0; }
form, .hit-heading { display: flex; align-items: end; flex-wrap: wrap; gap: 8px 14px; }
label { display: grid; gap: 4px; color: var(--fin-muted); font-size: 13px; }
label:first-child { flex: 1 1 200px; }
input, select, button { padding: 6px 10px; border: 1px solid var(--fin-border); border-radius: 8px; background: var(--fin-card-inset); color: var(--fin-text); }
button { cursor: pointer; }
button:disabled { opacity: .6; }
ol { padding-inline-start: 1.6em; }
li { border-top: 1px solid var(--fin-border); padding: 10px 0; }
.hit-heading { align-items: baseline; }
a { color: var(--fin-primary); }
small { color: var(--fin-muted); }
.excerpt { margin-top: 6px; white-space: pre-line; overflow-wrap: anywhere; max-height: 8em; overflow: auto; }
.page-label { color: var(--fin-text-2); font-size: 13px; scroll-margin-top: 112px; }
.pager { display: flex; gap: 8px; justify-content: flex-end; margin-top: 8px; }
</style>
