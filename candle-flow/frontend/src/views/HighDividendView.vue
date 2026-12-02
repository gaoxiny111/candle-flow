<script setup lang="ts">
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { RouterLink } from 'vue-router'
import {
  apiErrorText,
  fetchHighDividend,
  type HighDividendItem,
  type HighDividendReport,
} from '@/api'
import { formatSymbol, rememberSymbol } from '@/utils/symbol'
import { useWatchlistStore } from '@/stores/watchlist'

const watchlist = useWatchlistStore()

const universe = ref<'large_cap' | 'csi_div' | 'all'>('large_cap')
const pageSize = ref(50)
const page = ref(1)
const nameQuery = ref('')
const loading = ref(false)
const error = ref('')
const report = ref<HighDividendReport | null>(null)
const viewMode = ref<'all' | 'passed' | 'failed' | 'A' | 'B' | 'C'>('all')
let loadGen = 0
let pollTimer: ReturnType<typeof setTimeout> | null = null

const allItems = computed(() => report.value?.items || [])

function matchesName(it: HighDividendItem, q: string): boolean {
  if (!q) return true
  const name = (it.name || '').toLowerCase()
  const code = (it.code || '').toLowerCase()
  const sym = (it.symbol || '').toLowerCase()
  const plain = sym.replace(/\.(sh|sz|bj)$/i, '')
  return name.includes(q) || code.includes(q) || sym.includes(q) || plain.includes(q)
}

const filteredItems = computed(() => {
  const q = nameQuery.value.trim().toLowerCase()
  let list = allItems.value
  if (viewMode.value === 'passed') list = list.filter((x) => x.passed)
  else if (viewMode.value === 'failed') list = list.filter((x) => !x.passed)
  else if (viewMode.value === 'A') list = list.filter((x) => x.tier === 'A')
  else if (viewMode.value === 'B') list = list.filter((x) => x.tier === 'B')
  else if (viewMode.value === 'C') list = list.filter((x) => x.tier === 'C')
  if (q) list = list.filter((x) => matchesName(x, q))
  return list
})

const matchedACount = computed(
  () => report.value?.matched_a ?? allItems.value.filter((x) => x.tier === 'A').length,
)
const matchedBCount = computed(
  () => report.value?.matched_b ?? allItems.value.filter((x) => x.tier === 'B').length,
)
const matchedCCount = computed(
  () => report.value?.matched_c ?? allItems.value.filter((x) => x.tier === 'C').length,
)

const TIER_TEXT: Record<string, string> = {
  A: '①普通高股息',
  B: '②核心资产',
  C: '③银行特赦',
}

function tierText(it: HighDividendItem): string {
  if (!it.tier) return '—'
  return TIER_TEXT[it.tier] ?? it.tier
}

function tierClass(it: HighDividendItem): string {
  if (!it.tier) return 'tier-none'
  if (it.tier === 'C') return 'tier-c'
  return it.tier === 'B' ? 'tier-b' : 'tier-a'
}

const TIER_CN: Record<string, string> = { A: '①', B: '②', C: '③' }

function nearPrefix(it: HighDividendItem): string {
  if (it.passed || !it.nearest_tier) return ''
  return `距${TIER_CN[it.nearest_tier] ?? ''}档差：`
}

const totalPages = computed(() =>
  Math.max(1, Math.ceil(filteredItems.value.length / pageSize.value) || 1),
)

const items = computed(() => {
  const start = (page.value - 1) * pageSize.value
  return filteredItems.value.slice(start, start + pageSize.value)
})

const matchedCount = computed(
  () => report.value?.matched ?? report.value?.total_matched ?? allItems.value.filter((x) => x.passed).length,
)
const rejectedCount = computed(
  () => report.value?.rejected ?? allItems.value.filter((x) => !x.passed).length,
)

const isBuilding = computed(() => {
  const s = report.value?.status
  return s === 'computing' || s === 'refreshing'
})

const waitHint = computed(() => {
  if (report.value?.wait_hint) return report.value.wait_hint
  if (universe.value === 'large_cap') {
    return 'A股主板大盘（市值≥200亿，不含科创板/创业板）：先按三档估值快筛，仅过门者拉分红（通常 1～3 分钟）'
  }
  if (universe.value === 'csi_div') {
    return '中证红利内的主板成分股约 100 只，约 1～2 分钟'
  }
  return '沪深 A 股主板市值前 200，约 1～2 分钟'
})

const progressText = computed(() => {
  const p = report.value?.progress
  if (!p?.running && !isBuilding.value) return ''
  const planned = p?.planned ?? 0
  const done = p?.done ?? 0
  if (planned > 0) return `深扫分红 ${done}/${planned}`
  return '后台筛选中…'
})

const pageNumbers = computed(() => {
  const total = totalPages.value
  const cur = page.value
  const window = 5
  let start = Math.max(1, cur - Math.floor(window / 2))
  let end = Math.min(total, start + window - 1)
  start = Math.max(1, end - window + 1)
  const nums: number[] = []
  for (let i = start; i <= end; i++) nums.push(i)
  return nums
})

function clearPoll() {
  if (pollTimer != null) {
    clearTimeout(pollTimer)
    pollTimer = null
  }
}

function schedulePoll(gen: number) {
  clearPoll()
  pollTimer = setTimeout(() => {
    if (gen !== loadGen) return
    void load(false, true)
  }, 4000)
}

async function load(refresh = false, fromPoll = false) {
  const gen = ++loadGen
  if (!fromPoll) {
    loading.value = true
    error.value = ''
  }
  try {
    const { data } = await fetchHighDividend({
      universe: universe.value,
      top: 5000,
      limit: universe.value === 'all' ? 200 : undefined,
      refresh,
    })
    if (gen !== loadGen) return
    report.value = data.data || null
    const status = report.value?.status
    if (status === 'computing' || status === 'refreshing') {
      schedulePoll(gen)
    } else {
      clearPoll()
    }
  } catch (e) {
    if (gen !== loadGen) return
    error.value = apiErrorText(e, '高股息筛选失败')
    if (!fromPoll) report.value = null
    clearPoll()
  } finally {
    if (gen === loadGen && !fromPoll) loading.value = false
  }
}

onUnmounted(() => {
  loadGen += 1
  clearPoll()
})

function fmtPct(v: number | null | undefined, digits = 2) {
  if (v == null || Number.isNaN(Number(v))) return '—'
  return `${Number(v).toFixed(digits)}%`
}

function fmtNum(v: number | null | undefined, digits = 2) {
  if (v == null || Number.isNaN(Number(v))) return '—'
  return Number(v).toFixed(digits)
}

const SUB_LABELS: Record<string, string> = {
  profit: '盈利质量ROE',
  dividend: '股息稳定',
  cashflow: '现金流质量',
  valuation: '估值',
  liquidity: '市值流动性',
  // ②档核心资产维度名
  roe: '盈利质量ROE',
  cap: '市值流动性',
}

interface RankInfo {
  score: number
  position: string
  sub?: Record<string, number>
  trend_coef?: number
  abs_score?: number
  raw_score?: number
}

function rankOf(it: HighDividendItem): RankInfo | null {
  return (it.stock_rank ?? it.core_rank ?? it.bank_rank ?? null) as RankInfo | null
}

function bankPosClass(position: string): string {
  if (position === '底仓' || position === '底仓(收息)') return 'pos-core'
  if (position === '增强仓') return 'pos-enhance'
  if (position === '观察仓') return 'pos-watch'
  return 'pos-low'
}

function rankTitle(br: RankInfo): string {
  const parts = Object.entries(br.sub ?? {}).map(
    ([k, v]) => `${SUB_LABELS[k] ?? k} ${v}`,
  )
  const extra: string[] = []
  if (br.trend_coef != null) extra.push(`趋势系数 ${br.trend_coef}`)
  if (br.abs_score != null) extra.push(`绝对质量分 ${br.abs_score}`)
  const suffix = extra.length ? `｜${extra.join(' · ')}` : ''
  return `综合分 ${br.score}（${br.position}）：${parts.join(' · ')}${suffix}`
}

function addWatch(it: HighDividendItem) {
  rememberSymbol(it.symbol)
  void watchlist.add(it.symbol)
}

function goPage(p: number) {
  page.value = Math.min(totalPages.value, Math.max(1, p))
}

watch(universe, () => {
  page.value = 1
  void load(false)
})

watch([viewMode, nameQuery, pageSize], () => {
  page.value = 1
})

watch(totalPages, (tp) => {
  if (page.value > tp) page.value = tp
})

onMounted(() => {
  void load(false)
})
</script>

<template>
  <div class="hd-page">
    <header class="hd-head">
      <div>
        <h1>高股息选股</h1>
        <p class="sub">
          <b>候选池：仅 A 股主板</b>（沪 600/601/603/605 · 深 000/001/002/003），
          <b>不含科创板（688/689）与创业板（300/301）</b>。<br />
          <b>三档按行业分流</b>（非银行走①②档、银行走③档），命中任一档即入选
          （各档都不满足仍展示，并标注距较近档位的差距）：<br />
          <b>① 普通高股息（非银行）</b>：PE ≤ 15 · PB ≤ 1.5 · 市值 ≥ 200 亿 · 连续分红 3～5 年 ·
          近3年均息 ≥ 4% · 近1年息 ≥ 3% · 支付率 <b>30%～80%</b> · 近3年ROE均 ≥ 8% ·
          最新ROE ≥ 6% · 经营现金流/净利 ≥ 0.8（<b>严格执行</b>）。<br />
          <b>② 核心资产</b>：PE ≤ 25 · PB ≤ 8.0 · 市值 ≥ 1000 亿 · 连续分红 3～5 年 · 近3年均息 ≥ 3.0% ·
          近1年息 ≥ 2% · 支付率 25%～80% · 近3年ROE均 ≥ 12% · 最新ROE ≥ 12% · 经营现金流/净利 ≥ 0.6。<br />
          <b>③ 银行特赦（仅银行）</b>：PE ≤ 15 · PB ≤ 1.0 · 市值 ≥ 200 亿 · 连续分红 3～5 年 ·
          近3年均息 ≥ 3.5% · 近1年息 ≥ 3% · 支付率 25%～80% · 近3年ROE均 ≥ 8% · 最新ROE ≥ 6% ·
          <b>跳过经营现金流考核</b>（存款波动使该指标对银行无意义）。<br />
          银行身份按证券简称判定（含「银行」「农商行」；张家港行 002839 单列例外）。<br />
          分红口径：按<b>会计年度</b>归集（中期 + 末期同属一个年度，且只认已披露末期的年度），
          股息率 = 该年度每股现金分红 ÷ 现价。<br />
          优先用缓存，不必每日更新；要重算再点「重新筛选」。
        </p>
      </div>
      <button type="button" class="primary" :disabled="loading || isBuilding" @click="load(true)">
        {{ loading || isBuilding ? '筛选中…' : '重新筛选' }}
      </button>
    </header>

    <div class="filters">
      <label>
        初始池
        <select v-model="universe">
          <option value="large_cap">A股主板大盘（市值≥200亿）</option>
          <option value="csi_div">中证红利主板成分股</option>
          <option value="all">沪深主板市值前 200（演示）</option>
        </select>
      </label>
      <label class="search">
        名称
        <input
          v-model="nameQuery"
          type="search"
          placeholder="名称 / 代码，如 洋河、002304"
          autocomplete="off"
        />
      </label>
      <label>
        每页
        <select v-model.number="pageSize">
          <option :value="50">50</option>
          <option :value="100">100</option>
          <option :value="200">200</option>
        </select>
      </label>
      <div class="view-tabs" role="tablist">
        <button
          type="button"
          class="tab"
          :class="{ active: viewMode === 'all' }"
          @click="viewMode = 'all'"
        >
          全部
        </button>
        <button
          type="button"
          class="tab"
          :class="{ active: viewMode === 'passed' }"
          @click="viewMode = 'passed'"
        >
          命中
        </button>
        <button
          type="button"
          class="tab"
          :class="{ active: viewMode === 'A' }"
          @click="viewMode = 'A'"
        >
          ①普通高股息 {{ matchedACount }}
        </button>
        <button
          type="button"
          class="tab"
          :class="{ active: viewMode === 'B' }"
          @click="viewMode = 'B'"
        >
          ②核心资产 {{ matchedBCount }}
        </button>
        <button
          type="button"
          class="tab"
          :class="{ active: viewMode === 'C' }"
          @click="viewMode = 'C'"
        >
          ③银行特赦 {{ matchedCCount }}
        </button>
        <button
          type="button"
          class="tab"
          :class="{ active: viewMode === 'failed' }"
          @click="viewMode = 'failed'"
        >
          未命中
        </button>
      </div>
    </div>

    <div v-if="report" class="stats">
      <span>扫描 {{ report.scanned ?? '—' }}</span>
      <span class="ok">命中 {{ matchedCount }}</span>
      <span v-if="matchedACount" class="ok-a">① {{ matchedACount }}</span>
      <span v-if="matchedBCount" class="ok-b">② {{ matchedBCount }}</span>
      <span v-if="matchedCCount" class="ok-c">③ {{ matchedCCount }}</span>
      <span class="bad">未命中 {{ rejectedCount }}</span>
      <span>筛选后 {{ filteredItems.length }}</span>
      <span>本页 {{ items.length }}</span>
      <span>{{ report.pool_note || report.universe }}</span>
      <span v-if="report.cached">缓存</span>
      <span v-else-if="report.stale">旧缓存</span>
      <span v-if="report?.partial">快照缓存</span>
      <span v-if="isBuilding" class="building">{{ progressText || '后台筛选中…' }}</span>
    </div>

    <p v-if="error" class="err">{{ error }}</p>
    <p v-else-if="(loading || report?.status === 'computing') && !allItems.length" class="muted">
      正在后台筛选（{{ waitHint }}），本页会自动刷新…
    </p>
    <p v-else-if="report?.partial && allItems.length" class="muted">
      已用行情快照出榜，分红深扫进行中（{{ progressText || '…' }}），列表会自动补全。
    </p>
    <p v-else-if="!loading && !items.length" class="muted">
      {{
        nameQuery.trim()
          ? '无匹配名称/代码。'
          : viewMode === 'passed'
            ? '暂无命中标的。'
            : viewMode === 'A'
              ? '暂无命中①普通高股息档的标的。'
              : viewMode === 'B'
                ? '暂无命中②核心资产档的标的。'
                : viewMode === 'C'
                  ? '暂无命中③银行特赦档的标的。'
                  : viewMode === 'failed'
                    ? '暂无未命中标的。'
                    : '暂无数据。'
      }}
    </p>

    <div v-if="items.length" class="table-wrap">
      <table class="hd-table">
        <thead>
          <tr>
            <th>综合分</th>
            <th>#</th>
            <th>状态</th>
            <th>档位</th>
            <th>代码</th>
            <th>名称</th>
            <th>最新价</th>
            <th>近3年均息</th>
            <th>近1年息</th>
            <th>连续分红年</th>
            <th>支付率</th>
            <th>最新ROE</th>
            <th>近3年ROE均</th>
            <th>现金流/净利</th>
            <th>PE</th>
            <th>PB</th>
            <th>市值(亿)</th>
            <th>未通过</th>
            <th></th>
          </tr>
        </thead>
        <tbody>
          <tr
            v-for="(it, idx) in items"
            :key="it.symbol"
            :class="{ failed: !it.passed }"
          >
            <td class="num">
              <template v-if="rankOf(it)">
                <span
                  class="bank-score"
                  :class="bankPosClass(rankOf(it)!.position)"
                  :title="rankTitle(rankOf(it)!)"
                >{{ rankOf(it)!.score }}</span>
                <span class="bank-pos">{{ rankOf(it)!.position }}</span>
              </template>
              <template v-else>—</template>
            </td>
            <td>{{ (page - 1) * pageSize + idx + 1 }}</td>
            <td>
              <span class="badge" :class="it.passed ? 'badge-ok' : 'badge-bad'">
                {{ it.passed ? '命中' : '未命中' }}
              </span>
            </td>
            <td>
              <span class="tier" :class="tierClass(it)">{{ tierText(it) }}</span>
              <span v-if="it.is_bank" class="bank-tag" title="银行：走③银行特赦档（PB≤1.0 · 均息≥3.5% · 支付率25~80% · 跳过现金流）">
                银行
              </span>
            </td>
            <td>
              <RouterLink
                class="sym"
                :to="`/chart/${it.symbol}`"
                @click="rememberSymbol(it.symbol)"
              >
                {{ formatSymbol(it.symbol) }}
              </RouterLink>
            </td>
            <td>{{ it.name || '—' }}</td>
            <td class="num">{{ fmtNum(it.price) }}</td>
            <td class="num hot">{{ fmtPct(it.avg_div_yield_3y ?? it.avg_div_yield_5y) }}</td>
            <td class="num">{{ fmtPct(it.last_year_yield) }}</td>
            <td class="num">{{ it.consecutive_div_years ?? '—' }}</td>
            <td class="num">
              <template v-if="it.payout_ratio != null">{{ fmtPct(it.payout_ratio, 1) }}</template>
              <span v-else-if="it.payout_soft" class="soft">软通过</span>
              <template v-else>—</template>
            </td>
            <td class="num">{{ fmtPct(it.roe, 1) }}</td>
            <td class="num">{{ fmtPct(it.roe_avg_3y, 1) }}</td>
            <td class="num">{{ fmtNum(it.ocf_to_np, 2) }}</td>
            <td class="num">{{ fmtNum(it.pe_ttm, 1) }}</td>
            <td class="num">{{ fmtNum(it.pb, 2) }}</td>
            <td class="num">{{ fmtNum(it.market_cap_yi, 0) }}</td>
            <td class="fails">
              <template v-if="it.passed">—</template>
              <template v-else>
                <span v-if="nearPrefix(it)" class="near">{{ nearPrefix(it) }}</span
                >{{ (it.fail_reasons || []).join(' · ') || '—' }}
              </template>
            </td>
            <td>
              <button type="button" class="linkish" @click="addWatch(it)">加自选</button>
            </td>
          </tr>
        </tbody>
      </table>
    </div>

    <div v-if="filteredItems.length > 0" class="pager">
      <button type="button" class="pg-btn" :disabled="page <= 1" @click="goPage(page - 1)">
        上一页
      </button>
      <button
        v-if="pageNumbers[0] > 1"
        type="button"
        class="pg-btn"
        @click="goPage(1)"
      >
        1
      </button>
      <span v-if="pageNumbers[0] > 2" class="pg-ellipsis">…</span>
      <button
        v-for="n in pageNumbers"
        :key="n"
        type="button"
        class="pg-btn"
        :class="{ active: n === page }"
        @click="goPage(n)"
      >
        {{ n }}
      </button>
      <span v-if="pageNumbers[pageNumbers.length - 1] < totalPages - 1" class="pg-ellipsis">…</span>
      <button
        v-if="pageNumbers[pageNumbers.length - 1] < totalPages"
        type="button"
        class="pg-btn"
        @click="goPage(totalPages)"
      >
        {{ totalPages }}
      </button>
      <button
        type="button"
        class="pg-btn"
        :disabled="page >= totalPages"
        @click="goPage(page + 1)"
      >
        下一页
      </button>
      <span class="pg-meta">第 {{ page }} / {{ totalPages }} 页 · 共 {{ filteredItems.length }} 条</span>
    </div>

    <ul v-if="report?.notes?.length" class="notes">
      <li v-for="(n, i) in report.notes" :key="i">{{ n }}</li>
    </ul>
  </div>
</template>

<style scoped>
.hd-page {
  display: flex;
  flex-direction: column;
  gap: var(--space-md);
}
.hd-head {
  display: flex;
  justify-content: space-between;
  align-items: flex-start;
  gap: var(--space-md);
}
.hd-head h1 {
  margin: 0;
  font-size: 1.5rem;
}
.sub {
  margin: 0.35rem 0 0;
  color: var(--text-secondary);
  font-size: 0.92rem;
  max-width: 48rem;
}
.filters {
  display: flex;
  flex-wrap: wrap;
  gap: var(--space-md);
  align-items: center;
}
.filters label {
  display: flex;
  align-items: center;
  gap: 0.4rem;
  font-size: 0.9rem;
  color: var(--text-secondary);
}
.filters select,
.filters input {
  background: var(--bg-light);
  border: 1px solid var(--border-color);
  color: var(--text-primary);
  border-radius: 6px;
  padding: 0.3rem 0.5rem;
}
.filters .search input {
  min-width: 12rem;
}
.view-tabs {
  display: inline-flex;
  border: 1px solid var(--border-color);
  border-radius: 8px;
  overflow: hidden;
}
.tab {
  border: 0;
  background: var(--bg-light);
  color: var(--text-secondary);
  padding: 0.35rem 0.75rem;
  cursor: pointer;
  font-size: 0.88rem;
}
.tab.active {
  background: var(--color-primary);
  color: #fff;
}
.stats {
  display: flex;
  flex-wrap: wrap;
  gap: 0.75rem 1.25rem;
  font-size: 0.88rem;
  color: var(--text-secondary);
}
.stats .ok { color: #389e0d; font-weight: 600; }
.stats .ok-a { color: #389e0d; font-weight: 600; }
.stats .ok-b { color: #1677ff; font-weight: 600; }
.stats .ok-c { color: #722ed1; font-weight: 600; }
.stats .bad { color: #cf1322; font-weight: 600; }
.stats .building { color: #d48806; font-weight: 600; }
.primary {
  background: var(--color-primary);
  color: #fff;
  border: none;
  border-radius: 8px;
  padding: 0.55rem 1rem;
  cursor: pointer;
}
.primary:disabled {
  opacity: 0.6;
  cursor: not-allowed;
}
.err {
  color: var(--color-danger, #c0392b);
}
.muted {
  color: var(--text-secondary);
}
.table-wrap {
  overflow-x: auto;
  border: 1px solid var(--border-color);
  border-radius: 10px;
}
.hd-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 0.92rem;
}
.hd-table th,
.hd-table td {
  padding: 0.55rem 0.65rem;
  border-bottom: 1px solid var(--border-color);
  text-align: left;
  white-space: nowrap;
}
.hd-table th {
  background: var(--bg-light);
  font-weight: 600;
  color: var(--text-secondary);
}
.hd-table tr.failed {
  opacity: 0.72;
  background: rgba(0, 0, 0, 0.015);
}
.num {
  font-variant-numeric: tabular-nums;
  text-align: right !important;
}
.hot {
  color: var(--color-primary);
  font-weight: 600;
}
.sym {
  color: var(--color-primary);
  text-decoration: none;
  font-weight: 600;
}
.badge {
  display: inline-block;
  padding: 2px 8px;
  border-radius: 4px;
  font-size: 12px;
  font-weight: 600;
}
.badge-ok {
  background: rgba(82, 196, 26, 0.12);
  color: #389e0d;
}
.badge-bad {
  background: rgba(0, 0, 0, 0.06);
  color: #8c8c8c;
}
.tier {
  display: inline-block;
  padding: 2px 8px;
  border-radius: 4px;
  font-size: 12px;
  font-weight: 600;
}
.tier-a {
  background: rgba(82, 196, 26, 0.12);
  color: #389e0d;
}
.tier-b {
  background: rgba(22, 119, 255, 0.12);
  color: #1677ff;
}
.tier-c {
  background: rgba(114, 46, 209, 0.12);
  color: #722ed1;
}
.tier-none {
  background: transparent;
  color: #bfbfbf;
  font-weight: 400;
  padding-left: 0;
}
.bank-tag {
  display: inline-block;
  margin-left: 4px;
  padding: 2px 6px;
  border-radius: 4px;
  font-size: 11px;
  font-weight: 600;
  background: rgba(250, 140, 22, 0.12);
  color: #d46b08;
  vertical-align: middle;
}
.bank-score {
  display: inline-block;
  padding: 2px 6px;
  border-radius: 4px;
  font-size: 12px;
  font-weight: 700;
  margin-right: 4px;
}
.bank-pos {
  font-size: 11px;
  color: var(--text-secondary);
}
.bank-score.pos-core {
  background: rgba(245, 34, 45, 0.12);
  color: #cf1322;
}
.bank-score.pos-enhance {
  background: rgba(250, 140, 22, 0.14);
  color: #d46b08;
}
.bank-score.pos-watch {
  background: rgba(22, 119, 255, 0.12);
  color: #1677ff;
}
.bank-score.pos-low {
  background: transparent;
  color: var(--text-secondary);
  font-weight: 500;
}
.near {
  color: var(--text-secondary);
  font-weight: 600;
}
.fails {
  max-width: 280px;
  white-space: normal;
  font-size: 12px;
  color: #cf1322;
  line-height: 1.35;
}
.soft {
  color: #8c8c8c;
  font-size: 12px;
}
.linkish {
  background: none;
  border: none;
  color: var(--color-primary);
  cursor: pointer;
  padding: 0;
}
.pager {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 0.35rem;
}
.pg-btn {
  border: 1px solid var(--border-color);
  background: var(--bg-light);
  color: var(--text-primary);
  border-radius: 6px;
  padding: 0.3rem 0.65rem;
  cursor: pointer;
  font-size: 0.85rem;
  min-width: 2rem;
}
.pg-btn:disabled {
  opacity: 0.45;
  cursor: not-allowed;
}
.pg-btn.active {
  background: var(--color-primary);
  border-color: var(--color-primary);
  color: #fff;
}
.pg-ellipsis {
  color: var(--text-secondary);
  padding: 0 0.15rem;
}
.pg-meta {
  margin-left: 0.5rem;
  font-size: 0.85rem;
  color: var(--text-secondary);
}
.notes {
  margin: 0;
  padding-left: 1.1rem;
  color: var(--text-secondary);
  font-size: 0.85rem;
  line-height: 1.55;
}
@media (max-width: 768px) {
  .hd-head {
    flex-direction: column;
  }
  .filters .search input {
    min-width: 8rem;
  }
}
</style>
