<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { useRouter, RouterLink } from 'vue-router'
import { useKlineStore } from '@/stores/kline'
import { usePatternStore } from '@/stores/pattern'
import { useSignalStore } from '@/stores/signal'
import { useConfigStore } from '@/stores/config'
import { useWatchlistStore } from '@/stores/watchlist'
import {
  apiErrorText,
  analyzeFundamentalsBatch,
  fetchValuations,
  resolveSymbolQuery,
} from '@/api'
import type {
  FundamentalAnalysisReport,
  JobProgress,
  SymbolValuation,
} from '@/api'
import { isEtfSymbol, rememberSymbol, symbolName, tryNormalizeSymbol } from '@/utils/symbol'
import SymbolSearch from '@/components/SymbolSearch.vue'
import MacroSignalPanel from '@/components/MacroSignalPanel.vue'
import MerrillClock from '@/components/MerrillClock.vue'
import ProfitTopBoard from '@/components/ProfitTopBoard.vue'

const router = useRouter()
const kline = useKlineStore()
const pattern = usePatternStore()
const signal = useSignalStore()
const config = useConfigStore()
const watchlist = useWatchlistStore()

const searchQuery = ref('')
const followError = ref('')
const valuations = ref<Record<string, SymbolValuation>>({})
const valuationLoading = ref(false)
const analysisLoading = ref(false)
const analysisError = ref('')
const analysisProgress = ref<JobProgress | null>(null)
const analysisBySymbol = ref<Record<string, FundamentalAnalysisReport>>({})
const watchKind = ref<'stock' | 'etf'>('stock')
let percentileTimer: ReturnType<typeof setTimeout> | null = null
let analysisToken = 0

const watchedPatterns = computed(() => {
  const set = new Set(watchlist.symbols.map((s) => s.toUpperCase()))
  return pattern.patterns.filter((p) => set.has(p.symbol.toUpperCase()))
})

function guestSymbols() {
  return config.isAuthenticated ? undefined : watchlist.symbols
}

async function loadWatchlistData() {
  const symbols = guestSymbols()
  await Promise.all([
    pattern.fetchPatterns(undefined, true, symbols),
    signal.fetchSignals(undefined, undefined, true, symbols),
    loadValuations(),
  ])
}

async function loadValuations(opts?: { silent?: boolean; attempt?: number; symbols?: string[] }) {
  const syms = opts?.symbols || watchlist.symbols
  if (!syms.length) {
    valuations.value = {}
    return
  }
  if (!opts?.silent) valuationLoading.value = true
  try {
    const { data } = await fetchValuations(syms)
    const map: Record<string, SymbolValuation> = { ...valuations.value }
    let pending = false
    for (const row of data.data || []) {
      map[row.symbol.toUpperCase()] = row
      if (row.name) rememberSymbol(row.symbol, row.name)
      if (row.percentiles_pending) pending = true
    }
    valuations.value = map
    if (percentileTimer) {
      clearTimeout(percentileTimer)
      percentileTimer = null
    }
    const attempt = opts?.attempt ?? 0
    if (pending && attempt < 6) {
      percentileTimer = setTimeout(() => {
        loadValuations({ silent: true, attempt: attempt + 1, symbols: syms })
      }, 1200 + attempt * 400)
    }
  } catch {
    /* keep last snapshot */
  } finally {
    if (!opts?.silent) valuationLoading.value = false
  }
}

function tickerOf(sym: string) {
  const upper = sym.toUpperCase()
  return upper.endsWith('.FUT') ? upper.slice(0, -4) : upper
}

function pricePrefix(sym: string) {
  const code = sym.toUpperCase()
  if (code.startsWith('900') && code.endsWith('.SH')) return '$'
  return '¥'
}

function fmtPrice(sym: string, n: number | null | undefined) {
  if (n == null || Number.isNaN(n)) return '—'
  return `${pricePrefix(sym)}${n.toFixed(2)}`
}

function ratingLabel(score: number | null | undefined, letter: string | undefined) {
  if (letter) return letter
  if (score == null) return '—'
  if (score >= 90) return 'A'
  if (score >= 85) return 'A-'
  if (score >= 74) return 'B+'
  if (score >= 70) return 'B'
  if (score >= 65) return 'B-'
  if (score >= 55) return 'C'
  if (score >= 40) return 'D'
  return 'E'
}

type TechSignalTone = 'bull' | 'bear' | 'neutral' | 'wait'

function techSignalOf(sym: string): { label: string; tone: TechSignalTone } {
  const key = sym.toUpperCase()
  const pending = signal.signals.filter(
    (s) => s.symbol.toUpperCase() === key && s.status === 'pending',
  )
  const strongBuy = pending.find((s) => s.signal_type === 'buy' && s.signal_level === 'strong')
  if (strongBuy) return { label: '强看涨', tone: 'bull' }
  const buy = pending.find((s) => s.signal_type === 'buy')
  if (buy) return { label: '看涨', tone: 'bull' }
  const sell = pending.find((s) => s.signal_type === 'sell')
  if (sell) return { label: '看跌', tone: 'bear' }

  const pats = watchedPatterns.value
    .filter((p) => p.symbol.toUpperCase() === key)
    .sort((a, b) => String(b.candle_date).localeCompare(String(a.candle_date)))
  const latest = pats[0]
  if (latest) {
    if (latest.direction === 'bullish' && latest.score >= 80) return { label: '强看涨', tone: 'bull' }
    if (latest.direction === 'bullish') return { label: '中性', tone: 'neutral' }
    if (latest.direction === 'bearish' && latest.score >= 70) return { label: '调整', tone: 'bear' }
    if (latest.direction === 'bearish') return { label: '观望', tone: 'wait' }
  }
  return { label: '观望', tone: 'wait' }
}

function changeClass(n: number | null | undefined) {
  if (n == null || n === 0) return ''
  return n > 0 ? 'quote-up' : 'quote-down'
}

function fmtChange(n: number | null | undefined) {
  if (n == null || Number.isNaN(n)) return '—'
  const sign = n > 0 ? '+' : ''
  return `${sign}${n.toFixed(2)}%`
}

function fmtDividend(n: number | null | undefined) {
  if (n == null || Number.isNaN(n)) return '—'
  return `${n.toFixed(2)}%`
}

/** ETF 指数估值：档位 + PE 百分位；无法估值时带原因 */
function indexCell(sym: string) {
  const v = valuations.value[sym.toUpperCase()]
  const level = v?.index_level || ''
  const pct = v?.index_pe_percentile
  let tip = ''
  if (level) {
    const bits = [
      v?.index_name ? `${v.index_name} PE ${v.index_pe != null ? Number(v.index_pe).toFixed(2) : '—'}` : '',
      pct != null ? `PE 百分位 ${Number(pct).toFixed(1)}%` : '',
      v?.index_advice || '',
      v?.index_date ? `估值日期 ${v.index_date}` : '',
    ].filter(Boolean)
    tip = bits.join(' · ')
  } else {
    tip = v?.index_note || '指数估值待更新'
  }
  return {
    level: level || (v?.index_note ? '不适用' : '—'),
    tone: level ? (v?.index_level_tone || 'mid') : 'na',
    pct: pct != null ? `${Number(pct).toFixed(0)}%` : '',
    pe: v?.index_pe != null ? `PE ${Number(v.index_pe).toFixed(2)}` : '',
    tip,
  }
}

function rowOf(sym: string) {
  const key = sym.toUpperCase()
  const v = valuations.value[key]
  const analysis = analysisBySymbol.value[key]
  const tech = techSignalOf(sym)
  const skipFund = isEtfSymbol(sym)
  const analyzed = !skipFund && !!analysis && !analysis.skipped
  const composite = analyzed ? (analysis.composite_score ?? null) : null
  const dy = analyzed ? (v?.dividend_yield ?? analysis.market?.dividend_yield ?? null) : null
  const idx = indexCell(sym)
  return {
    symbol: sym,
    code: sym.split('.')[0] || tickerOf(sym),
    name: v?.name || analysis?.name || symbolName(sym) || '—',
    price: fmtPrice(sym, v?.price),
    change: fmtChange(v?.change_pct),
    changeClass: changeClass(v?.change_pct),
    dividend: fmtDividend(typeof dy === 'number' ? dy : null),
    composite: skipFund ? '—' : composite != null ? composite.toFixed(1) : analysisLoading.value ? '…' : '—',
    rating: skipFund ? '—' : ratingLabel(composite, analysis?.final_rating ?? undefined),
    indexLevel: idx.level,
    indexTone: idx.tone,
    indexPct: idx.pct,
    indexPe: idx.pe,
    indexTip: idx.tip,
    techLabel: tech.label,
    techTone: tech.tone,
  }
}

const stockSymbols = computed(() => watchlist.symbols.filter((s) => !isEtfSymbol(s)))
const etfSymbols = computed(() => watchlist.symbols.filter((s) => isEtfSymbol(s)))
const displaySymbols = computed(() =>
  watchKind.value === 'etf' ? etfSymbols.value : stockSymbols.value,
)
const displayRows = computed(() => displaySymbols.value.map(rowOf))
const boardEmpty = computed(() => !watchlist.symbols.length)
const kindEmpty = computed(() => !boardEmpty.value && !displaySymbols.value.length)
const showFundColumns = computed(() => watchKind.value === 'stock')
const showIndexColumn = computed(() => watchKind.value === 'etf')

onMounted(async () => {
  document.documentElement.setAttribute('data-theme', config.theme)
  await config.restoreSession()
  await config.loadConfig()
  await watchlist.load()
  if (!stockSymbols.value.length && etfSymbols.value.length) watchKind.value = 'etf'
  await loadWatchlistData()
})

onUnmounted(() => {
  analysisToken += 1
  if (percentileTimer) clearTimeout(percentileTimer)
})

async function resolveCurrent() {
  const text = searchQuery.value.trim()
  if (!text) throw new Error('请输入股票名称或代码')
  const asCode = tryNormalizeSymbol(text)
  if (asCode) return asCode
  const { data } = await resolveSymbolQuery(text)
  const resolved = data.data
  if (!resolved?.symbol) throw new Error(`未找到股票: ${text}`)
  rememberSymbol(resolved.symbol, resolved.name)
  return resolved.symbol
}

function onSelect(hit: { symbol: string; name: string }) {
  if (hit.name) rememberSymbol(hit.symbol, hit.name)
  searchQuery.value = hit.symbol
  followError.value = ''
}

async function onWatchFromSearch(hit: { symbol: string; name: string; watched: boolean }) {
  followError.value = ''
  if (hit.name) rememberSymbol(hit.symbol, hit.name)
  if (hit.watched) {
    watchKind.value = isEtfSymbol(hit.symbol) ? 'etf' : 'stock'
    try {
      await pattern.scanPatterns(hit.symbol)
    } catch {
      /* 行情源失败时仍保留自选 */
    }
  }
  await loadWatchlistData()
}

async function openChart() {
  followError.value = ''
  try {
    const sym = await resolveCurrent()
    router.push(`/chart/${sym}`)
  } catch (e) {
    followError.value = e instanceof Error ? e.message : '无法打开图表'
  }
}

const analysisProgressPct = computed(() => {
  const p = analysisProgress.value
  if (!p) return 0
  if (p.pct != null) return Math.max(0, Math.min(100, Number(p.pct)))
  const tot = Number(p.total || 0)
  const done = Number(p.done || 0)
  return tot > 0 ? Math.round((100 * done) / tot) : 0
})

async function loadAnalysisReports() {
  const syms = stockSymbols.value
  const token = ++analysisToken
  if (!syms.length) {
    analysisBySymbol.value = {}
    analysisLoading.value = false
    analysisError.value = ''
    analysisProgress.value = null
    return
  }
  analysisLoading.value = true
  analysisError.value = ''
  analysisProgress.value = { status: 'running', message: '批量分析启动中…', pct: 0 }
  try {
    const { data } = await analyzeFundamentalsBatch(syms, (job) => {
      if (token !== analysisToken) return
      analysisProgress.value = job
    })
    if (token !== analysisToken) return
    const map: Record<string, FundamentalAnalysisReport> = {}
    for (const report of data.data?.items || []) {
      if (!report || report.skipped) continue
      map[report.symbol.toUpperCase()] = report
      if (report.name) rememberSymbol(report.symbol, report.name)
    }
    analysisBySymbol.value = map
  } catch (e) {
    if (token !== analysisToken) return
    analysisError.value = apiErrorText(e, '基本面分析失败')
  } finally {
    if (token === analysisToken) {
      analysisLoading.value = false
      analysisProgress.value = null
    }
  }
}

function openDetail(sym: string) {
  router.push(`/chart/${sym}`)
}

</script>

<template>
  <div class="dashboard">
    <section class="hero card">
      <div class="hero-search">
        <SymbolSearch
          v-model="searchQuery"
          placeholder="输入名称或代码，如 茅台、600519"
          @select="onSelect"
          @watch="onWatchFromSearch"
          @error="followError = $event"
        />
        <button class="btn-primary" :disabled="!searchQuery.trim()" @click="openChart">查看</button>
      </div>
      <p v-if="followError" class="follow-error">{{ followError }}</p>
    </section>

    <section class="card">

      <div class="watch-head">
        <h2>我的关注</h2>
        <div class="watch-head-actions">
          <span v-if="valuationLoading" class="hold-scanning">行情更新中…</span>
          <span v-else-if="analysisLoading" class="hold-scanning">
            {{ analysisProgress?.message || '基本面计算中…' }} {{ analysisProgressPct }}%
          </span>
          <button
            v-if="watchKind === 'stock' && stockSymbols.length"
            type="button"
            class="btn-secondary"
            :disabled="analysisLoading"
            @click="loadAnalysisReports"
          >
            {{ analysisLoading ? '计算中…' : '计算基本面' }}
          </button>
        </div>
      </div>
      <div v-if="analysisLoading" class="progress-block">
        <div class="progress-track"><div class="progress-fill" :style="{ width: `${analysisProgressPct}%` }" /></div>
      </div>
      <div v-if="!boardEmpty" class="watch-tabs" role="tablist">
        <button
          type="button"
          class="watch-tab"
          :class="{ active: watchKind === 'stock' }"
          role="tab"
          @click="watchKind = 'stock'"
        >
          个股<span class="tab-count">{{ stockSymbols.length }}</span>
        </button>
        <button
          type="button"
          class="watch-tab"
          :class="{ active: watchKind === 'etf' }"
          role="tab"
          @click="watchKind = 'etf'"
        >
          ETF<span class="tab-count">{{ etfSymbols.length }}</span>
        </button>
      </div>
      <p v-if="analysisError" class="follow-error">{{ analysisError }}</p>

      <div v-if="boardEmpty" class="empty">搜索结果里点「加自选」，这里会展示股票与分析摘要。</div>
      <div v-else-if="kindEmpty" class="empty">
        {{ watchKind === 'etf' ? '暂无 ETF，可在搜索结果里加自选。' : '暂无个股，可在搜索结果里加自选。' }}
      </div>
      <template v-else>
      <div class="watch-table-wrap">
      <table class="watch-table">
        <thead>
          <tr>
            <th>{{ watchKind === 'etf' ? '名称' : '股票' }}</th>
            <th>代码</th>
            <th>价格</th>
            <th>涨跌</th>
            <th v-if="showIndexColumn" title="按其跟踪指数的 PE 历史百分位分档">指数估值</th>
            <th v-if="showFundColumns">股息率</th>
            <th v-if="showFundColumns">综合分</th>
            <th v-if="showFundColumns">评级</th>
            <th>技术信号</th>
            <th>操作</th>
          </tr>
        </thead>
        <tbody>
          <tr v-for="row in displayRows" :key="row.symbol" class="watch-row">
            <td class="symbol-name">{{ row.name }}</td>
            <td class="symbol-code">{{ row.code }}</td>
            <td>{{ row.price }}</td>
            <td :class="row.changeClass">{{ row.change }}</td>
            <td v-if="showIndexColumn" class="index-cell">
              <span class="idx-chip" :class="'idx-' + row.indexTone" :title="row.indexTip">
                {{ row.indexLevel }}
              </span>
              <span v-if="row.indexPct" class="idx-pct" :title="row.indexTip">{{ row.indexPct }}</span>
            </td>
            <td v-if="showFundColumns" class="div-cell">{{ row.dividend }}</td>
            <td v-if="showFundColumns" class="score-cell">{{ row.composite }}</td>
            <td v-if="showFundColumns" class="rating-cell">{{ row.rating }}</td>
            <td>
              <span class="tech-signal" :class="row.techTone">
                <span class="tech-dot" />
                {{ row.techLabel }}
              </span>
            </td>
            <td>
              <button type="button" class="link-btn" @click="openDetail(row.symbol)">详情</button>
            </td>
          </tr>
        </tbody>
      </table>
      </div>
      <p v-if="showIndexColumn" class="idx-legend">
        指数估值按跟踪指数的 PE 历史百分位分档：<span class="idx-low">＜30% 低估</span>（加倍定投，基准的 1.5~2 倍）·
        <span class="idx-mid">30~70% 合理</span>（按基准正常定投）·
        <span class="idx-high">70~85% 偏高</span>（减半或暂停新增）·
        <span class="idx-over">＞85% 高估</span>（暂停定投，考虑分批止盈）。
        商品类（如黄金）无 PE 口径，不参与分档。
      </p>
      <div class="watch-cards">
        <article v-for="row in displayRows" :key="'m-' + row.symbol" class="watch-card">
          <div class="watch-card-head">
            <div>
              <div class="watch-card-name">{{ row.name }}</div>
              <div class="symbol-code">{{ row.code }}</div>
            </div>
            <button type="button" class="link-btn" @click="openDetail(row.symbol)">详情</button>
          </div>
          <div class="watch-card-quote">
            <span>{{ row.price }}</span>
            <span :class="row.changeClass">{{ row.change }}</span>
          </div>
          <div class="watch-card-metrics">
            <div v-if="showIndexColumn">
              <span class="k">指数估值</span>
              <span>
                <span class="idx-chip" :class="'idx-' + row.indexTone">{{ row.indexLevel }}</span>
                <span v-if="row.indexPct" class="idx-pct">{{ row.indexPct }}</span>
              </span>
            </div>
            <template v-if="showFundColumns">
              <div><span class="k">股息率</span><span>{{ row.dividend }}</span></div>
              <div><span class="k">综合分</span><span>{{ row.composite }}</span></div>
              <div><span class="k">评级</span><span>{{ row.rating }}</span></div>
            </template>
            <div class="watch-card-tech">
              <span class="tech-signal" :class="row.techTone">
                <span class="tech-dot" />
                {{ row.techLabel }}
              </span>
            </div>
          </div>
        </article>
      </div>
      </template>

    </section>

    <!-- 宏观配置信号 + A股巴菲特指标（与资产配置页共用同一组件） -->
    <MacroSignalPanel />

    <!-- 美林投资时钟：官方制造业 PMI × CPI 同比四象限 -->
    <MerrillClock />

    <!-- 榜单：归母净利润 TOP 10 -->
    <section class="card ranking">
      <div class="watch-head">
        <h2>榜单</h2>
        <div class="watch-head-actions">
          <span class="hold-scanning">归母净利润 TOP 10</span>
          <RouterLink to="/profit-top" class="link-btn">完整榜单 →</RouterLink>
        </div>
      </div>
      <ProfitTopBoard :limit="10" />
    </section>
  </div>
</template>

<style scoped>
.dashboard { display: flex; flex-direction: column; gap: var(--space-lg); }
.hero h1 { font-size: 28px; margin-bottom: var(--space-sm); }
.hero p { color: var(--text-secondary); margin-bottom: var(--space-lg); }
.hero-search { display: flex; gap: var(--space-sm); margin-bottom: var(--space-md); max-width: 640px; position: relative; z-index: 30; overflow: visible; }
.hero-search :deep(.symbol-search) { flex: 1; }
.follow-error { color: #f5222d; font-size: 13px; margin: -8px 0 var(--space-md); }
.hero-actions { display: flex; gap: var(--space-md); }
.watch-table-wrap { margin-top: var(--space-sm); overflow-x: auto; }
.watch-cards { display: none; }
.watch-row { cursor: default; }
.score-cell, .rating-cell, .div-cell { font-variant-numeric: tabular-nums; font-weight: 600; }
/* —— 指数估值（ETF）：档位色块 + PE 百分位 —— */
.index-cell { white-space: nowrap; }
.idx-chip {
  display: inline-block;
  padding: 0 7px;
  border-radius: 4px;
  font-size: 12px;
  font-weight: 600;
  line-height: 18px;
  background: color-mix(in srgb, currentColor 12%, transparent);
  border: 1px solid color-mix(in srgb, currentColor 32%, transparent);
}
.idx-pct {
  margin-left: 6px;
  font-size: 12px;
  color: var(--text-secondary);
  font-variant-numeric: tabular-nums;
}
/* 低估=绿、高估=红，与既有 .pct-cheap/.pct-rich 口径一致 */
.idx-low { color: #389e0d; }
.idx-mid { color: var(--text-secondary); }
.idx-high { color: #d46b08; }
.idx-over { color: #cf1322; }
.idx-na { color: var(--text-secondary); background: transparent; border-color: transparent; font-weight: 400; }
[data-theme='dark'] .idx-low { color: #73d13d; }
[data-theme='dark'] .idx-mid { color: #c9cdd4; }
[data-theme='dark'] .idx-high { color: #ffc53d; }
[data-theme='dark'] .idx-over { color: #ff7875; }
.idx-legend {
  margin: var(--space-md) 0 0;
  font-size: 12px;
  line-height: 1.7;
  color: var(--text-secondary);
}
.idx-legend .idx-low, .idx-legend .idx-mid, .idx-legend .idx-high, .idx-legend .idx-over {
  font-weight: 600;
  border: 0;
}
.tech-signal {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  font-size: 13px;
}
.tech-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  flex-shrink: 0;
}
.tech-signal.bull .tech-dot { background: #f5222d; }
.tech-signal.neutral .tech-dot { background: #f5222d; }
.tech-signal.wait .tech-dot { background: #faad14; }
.tech-signal.bear .tech-dot { background: #52c41a; }
.link-btn {
  border: 0;
  background: transparent;
  color: var(--color-primary);
  cursor: pointer;
  font-size: 14px;
  padding: 0;
}
.link-btn:hover { text-decoration: underline; }
.quote-up { color: var(--color-up); }
.quote-down { color: var(--color-down); }
.pct { font-size: 12px; color: var(--text-secondary); line-height: 1.35; }
.pct-cheap { color: var(--color-down); }
.pct-rich { color: var(--color-up); }
.chip-x {
  display: inline-flex;
  width: 16px;
  height: 16px;
  align-items: center;
  justify-content: center;
  border-radius: 50%;
  color: var(--text-secondary);
}
.chip-x:hover { background: rgba(0, 0, 0, 0.08); color: #f5222d; }
.watch-sync-hint { color: var(--text-secondary); font-size: 13px; margin: 0 0 var(--space-md); }
.watch-sync-hint a { color: var(--color-primary); }
.watch-head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: var(--space-md);
  margin-bottom: var(--space-sm);
  flex-wrap: wrap;
}
.watch-head h2 { margin: 0; }
.watch-head-actions {
  display: flex;
  align-items: center;
  gap: var(--space-md);
  flex-wrap: wrap;
}
.btn-secondary {
  border: 1px solid var(--border-color);
  background: transparent;
  color: var(--text-primary);
  border-radius: 6px;
  padding: 6px 12px;
  font-size: 13px;
  cursor: pointer;
}
.btn-secondary:disabled { opacity: 0.55; cursor: not-allowed; }
.hold-scanning { font-size: 13px; color: var(--text-secondary); }
.progress-block { margin: 0 0 var(--space-md); }
.progress-track {
  height: 8px;
  border-radius: 999px;
  background: var(--bg-page, #f0f2f5);
  overflow: hidden;
}
.progress-fill {
  height: 100%;
  background: var(--color-primary);
  transition: width 0.25s ease;
}
.watch-tabs {
  display: flex;
  gap: 0;
  margin: 0 0 var(--space-md);
  border-bottom: 1px solid var(--border-color);
  overflow-x: auto;
}
.watch-tab {
  flex: 0 0 auto;
  padding: 10px 14px;
  background: transparent;
  border: none;
  border-bottom: 2px solid transparent;
  border-radius: 0;
  color: var(--text-secondary);
  font-size: 14px;
  font-weight: 500;
  white-space: nowrap;
  transition: color 0.15s, border-color 0.15s;
}
.watch-tab:hover { color: var(--text-primary); }
.watch-tab.active {
  color: var(--color-primary);
  border-bottom-color: var(--color-primary);
}
.tab-count {
  margin-left: 6px;
  font-size: 12px;
  font-weight: 600;
  color: var(--text-secondary);
  font-variant-numeric: tabular-nums;
}
.watch-tab.active .tab-count { color: var(--color-primary); }
.hold-scanning { font-size: 13px; color: var(--color-primary); }
.fund-cell, .hold-cell { min-width: 150px; max-width: 280px; }
.fund-detail, .hold-detail {
  margin: 4px 0 0;
  font-size: 12px;
  color: var(--text-secondary);
  line-height: 1.4;
}
.fund-badge {
  display: inline-block;
  font-size: 11px;
  font-weight: 600;
  padding: 1px 6px;
  border-radius: 4px;
  border: 1px solid;
}
.fund-badge.strong {
  color: var(--color-down);
  border-color: rgba(82, 196, 26, 0.4);
  background: rgba(82, 196, 26, 0.08);
}
.fund-badge.mid {
  color: #d46b08;
  border-color: rgba(250, 140, 22, 0.4);
  background: rgba(250, 140, 22, 0.08);
}
.fund-badge.weak {
  color: var(--color-up);
  border-color: rgba(245, 34, 45, 0.35);
  background: rgba(245, 34, 45, 0.06);
}
.fund-badge.na {
  color: var(--text-secondary);
  border-color: var(--border-color);
  background: transparent;
}
.hold-pending, .hold-muted { color: var(--text-secondary); font-size: 13px; }
.watch-row.has-hold { background: color-mix(in srgb, var(--color-primary) 4%, transparent); }
.badge {
  display: inline-block;
  font-size: 11px;
  font-weight: 600;
  padding: 1px 6px;
  border-radius: 4px;
  border: 1px solid;
}
.badge.add { color: var(--color-down); border-color: rgba(82, 196, 26, 0.4); background: rgba(82, 196, 26, 0.08); }
.badge.reduce { color: #d46b08; border-color: rgba(250, 140, 22, 0.4); background: rgba(250, 140, 22, 0.08); }
.badge.exit { color: var(--color-up); border-color: rgba(245, 34, 45, 0.35); background: rgba(245, 34, 45, 0.06); }
.badge.hold { color: var(--text-secondary); border-color: var(--border-color); background: transparent; }
.empty { color: var(--text-secondary); padding: var(--space-lg); text-align: center; }
.symbol-code { font-variant-numeric: tabular-nums; white-space: nowrap; }
.symbol-name { color: var(--text-secondary); }
@media (max-width: 768px) {
  .hero h1 { font-size: 22px; }
  .hero-search { max-width: none; flex-wrap: wrap; }
  .hero-search .btn-primary { width: 100%; }
  .watch-table-wrap { display: none; }
  .watch-cards { display: flex; flex-direction: column; gap: 8px; }
  .watch-card {
    border: 1px solid var(--border-color);
    border-radius: 8px;
    padding: 10px 12px;
    cursor: pointer;
  }
  .watch-card-head { display: flex; justify-content: space-between; align-items: flex-start; gap: 8px; }
  .watch-card-name { font-weight: 600; }
  .watch-card-quote { display: flex; gap: 10px; align-items: baseline; font-size: 18px; font-weight: 700; margin: 6px 0; }
  .watch-card-metrics { display: grid; grid-template-columns: 1fr 1fr; gap: 4px 12px; font-size: 13px; }
  .watch-card-metrics > div { display: flex; flex-wrap: wrap; align-items: baseline; gap: 4px; }
  .watch-card-metrics .k { color: var(--text-secondary); margin-right: 0; }
  .watch-card-signals { margin-top: 8px; padding-top: 8px; border-top: 1px solid var(--border-color); display: flex; flex-direction: column; gap: 8px; }
  .watch-card.has-hold { border-color: color-mix(in srgb, var(--color-primary) 35%, var(--border-color)); }
  th, td { padding: 8px; }
  .table-scroll { overflow-x: auto; -webkit-overflow-scrolling: touch; }
}
</style>
