<script setup lang="ts">
import { computed, nextTick, onMounted, ref } from 'vue'
import MacroSignalPanel from '@/components/MacroSignalPanel.vue'
import {
  bulkSaveAllocationHoldings,
  calculateAllocation,
  createAllocationHolding,
  deleteAllocationHolding,
  fetchAllocationConfig,
  fetchAllocationHoldings,
  fetchAllocationOptions,
  fetchAllocationSignals,
  fetchLatestAllocation,
  ocrAllocationImage,
  parseAllocationImport,
  refreshAllocationPrices,
  saveAllocationConfig,
  setAllocationSignalStatus,
  updateAllocationHolding,
  type AllocationClassOption,
  type AllocationConfig,
  type AllocationHolding,
  type AllocationImportRow,
  type AllocationOptions,
  type AllocationSignal,
  type RebalanceResult,
} from '@/api'

const options = ref<AllocationOptions | null>(null)
const config = ref<AllocationConfig | null>(null)
const configDraft = ref<Record<string, any>>({})
const holdings = ref<AllocationHolding[]>([])
const result = ref<RebalanceResult | null>(null)
const signals = ref<AllocationSignal[]>([])
const loading = ref(false)
const busy = ref(false)
const message = ref('')
const showImport = ref(false)
const importText = ref('')
const importRows = ref<AllocationImportRow[]>([])
const importWarnings = ref<string[]>([])
const ocrRawText = ref('')
const fileInput = ref<HTMLInputElement | null>(null)
const ocrBusy = ref(false)

const CLASS_COLORS: Record<string, string> = {
  bond: '#8c8c8c',
  core: '#1890ff',
  satellite: '#722ed1',
  gold: '#faad14',
}

const classLabel = (key: string) =>
  options.value?.classes.find((c) => c.key === key)?.label || key

const fmtMoney = (v: number | undefined | null) =>
  `¥${Number(v || 0).toLocaleString('zh-CN', { maximumFractionDigits: 0 })}`

const fmtPct = (v: number | undefined | null, digits = 2) =>
  `${Number(v || 0).toFixed(digits)}%`

const fmtSignedMoney = (v: number | undefined | null) => {
  const n = Number(v || 0)
  return `${n > 0 ? '+' : n < 0 ? '-' : ''}¥${Math.abs(n).toLocaleString('zh-CN', { maximumFractionDigits: 0 })}`
}

const fmtSignedPct = (v: number | undefined | null, digits = 2) => {
  const n = Number(v || 0)
  return `${n > 0 ? '+' : ''}${n.toFixed(digits)}%`
}

const shortDate = (v: string | undefined | null) => (v ? v.slice(5) : '')

const dailyClass = (v: number | undefined | null) => {
  const n = Number(v || 0)
  return n > 0 ? 'up' : n < 0 ? 'down' : ''
}

const fmtDev = (v: number | undefined | null) => {
  const n = Number(v || 0)
  return `${n > 0 ? '+' : ''}${n.toFixed(2)}pp`
}

const statusText = (s: string) =>
  s === 'alert' ? '触发调仓' : s === 'watch' ? '接近边界' : '正常'

// PE 百分位：个股取自身历史分位，基金取所跟踪指数分位；无口径时给出原因
const peCell = (h: AllocationHolding) => {
  const tip = h.pe_note
    ? h.pe_note
    : h.pe_source
      ? `${h.pe_source} PE 历史百分位（越低越便宜）`
      : '暂无 PE 百分位数据'
  if (h.pe_percentile == null) return { text: '—', tone: 'na', tip }
  const pct = Number(h.pe_percentile).toFixed(1)
  return {
    text: `${pct}%`,
    tone: h.pe_tone || 'mid',
    tip: `${tip} · ${h.pe_level || ''}（${pct}%）`,
  }
}

const gauge = (c: { pct: number; range_min: number; range_max: number }) => {
  // 以 [min-8, max+8] 为可视范围，超界仍留在轨道内
  const lo = c.range_min - 8
  const hi = c.range_max + 8
  const clamp = (v: number) => Math.max(0, Math.min(100, (v - lo) / (hi - lo) * 100))
  return {
    bandLeft: `${clamp(c.range_min)}%`,
    bandWidth: `${clamp(c.range_max) - clamp(c.range_min)}%`,
    markerLeft: `${clamp(c.pct)}%`,
  }
}

// 后端 market_value 已按 USD 汇率折算；前端不再自行相乘，避免 B 股漏算汇率
const holdingMarketValue = (h: AllocationHolding) =>
  Number(h.market_value && h.market_value > 0
    ? h.market_value
    : (h.manual_market_value && h.manual_market_value > 0
      ? h.manual_market_value
      : (h.quantity || 0) * (h.current_price || 0) * (h.currency === 'USD' ? (h.fx_rate || 1) : 1)))

const totalByClass = computed(() => {
  const map: Record<string, number> = {}
  for (const h of holdings.value) {
    map[h.asset_class] = (map[h.asset_class] || 0) + holdingMarketValue(h)
  }
  return map
})

const totalValue = computed(() =>
  Object.values(totalByClass.value).reduce((a, b) => a + b, 0),
)

// 持有收益（累计）只统计后端算得出的行；成本价缺失的行不猜值、不纳入分母
const pnlRows = computed(() => holdings.value.filter(
  (h) => h.pnl !== null && h.pnl !== undefined,
))
const holdingPnlTotal = computed(() =>
  pnlRows.value.reduce((sum, h) => sum + Number(h.pnl), 0),
)
const holdingCostTotal = computed(() =>
  pnlRows.value.reduce((sum, h) => sum + holdingMarketValue(h) - Number(h.pnl), 0),
)
const holdingPnlPct = computed(() =>
  holdingCostTotal.value > 0 ? holdingPnlTotal.value / holdingCostTotal.value * 100 : null,
)
const dailyPnlTotal = computed(() =>
  holdings.value.reduce((sum, h) => sum + Number(h.daily_pnl || 0), 0),
)

async function loadAll() {
  loading.value = true
  try {
    const [optRes, cfgRes, holdRes, latestRes, sigRes] = await Promise.all([
      fetchAllocationOptions(),
      fetchAllocationConfig(),
      fetchAllocationHoldings(),
      fetchLatestAllocation(),
      fetchAllocationSignals(50),
    ])
    options.value = optRes.data
    config.value = cfgRes.data
    holdings.value = holdRes.data
    result.value = latestRes.data
    signals.value = sigRes.data
    const c = cfgRes.data
    configDraft.value = {
      deviation_threshold: c.deviation_threshold,
      proxies: { ...c.proxy_symbols },
      ...Object.fromEntries(
        Object.entries(c.ranges).flatMap(([k, r]) => [
          [`${k}_min`, r.min],
          [`${k}_max`, r.max],
        ]),
      ),
    }
  } catch (e: any) {
    message.value = `加载失败：${e.message}`
  } finally {
    loading.value = false
  }
}

async function saveConfig() {
  busy.value = true
  message.value = ''
  try {
    const body: Record<string, any> = {
      deviation_threshold: Number(configDraft.value.deviation_threshold),
      proxy_symbols: { ...(configDraft.value.proxies || {}) },
    }
    for (const cls of options.value?.classes || []) {
      body[`${cls.key}_min`] = Number(configDraft.value[`${cls.key}_min`])
      body[`${cls.key}_max`] = Number(configDraft.value[`${cls.key}_max`])
    }
    const res = await saveAllocationConfig(body)
    config.value = res.data
    message.value = '目标配置已保存。下次「重新平衡」按新阈值判定。'
    await recalc(false)
  } catch (e: any) {
    message.value = `保存失败：${e.message}`
  } finally {
    busy.value = false
  }
}

async function recalc(refresh = true) {
  busy.value = true
  try {
    const res = await calculateAllocation(refresh)
    result.value = res.data
    const sig = await fetchAllocationSignals(50)
    signals.value = sig.data
    if (refresh) {
      const h = await fetchAllocationHoldings()
      holdings.value = h.data
    }
  } catch (e: any) {
    message.value = `计算失败：${e.message}`
  } finally {
    busy.value = false
  }
}

async function refreshPrices() {
  busy.value = true
  message.value = ''
  try {
    const res = await refreshAllocationPrices()
    const d = res.data
    message.value = `已更新 ${d.refreshed} 条行情；失败 ${d.failed.length} 条${d.failed.length ? `（${d.failed.map((f) => f.symbol).join('、')}）` : ''}。${d.fallback_note}`
    await recalc(false)
    // 刷新已写库，必须重新拉取持仓，否则表格仍停留在刷新前的快照（行情看似没更新）
    const h = await fetchAllocationHoldings()
    holdings.value = h.data
  } catch (e: any) {
    message.value = `刷新失败：${e.message}`
  } finally {
    busy.value = false
  }
}

async function saveRow(row: AllocationHolding) {
  busy.value = true
  message.value = ''
  try {
    const payload = { ...row }
    delete (payload as any).market_value
    delete (payload as any).pnl
    delete (payload as any).pnl_pct
    delete (payload as any).daily_pnl
    delete (payload as any).daily_pct
    delete (payload as any).daily_basis
    delete (payload as any).prev_price
    delete (payload as any).prev_price_date
    delete (payload as any).instrument_label
    delete (payload as any).class_label
    // PE 分位是后端挂上的展示字段，不回写持仓
    delete (payload as any).pe_percentile
    delete (payload as any).pe_level
    delete (payload as any).pe_tone
    delete (payload as any).pe_source
    delete (payload as any).pe_note
    payload.manual_market_value = payload.manual_market_value ? Number(payload.manual_market_value) : null
    if (row.id) await updateAllocationHolding(row.id, payload)
    else await createAllocationHolding(payload)
    const h = await fetchAllocationHoldings()
    holdings.value = h.data
    message.value = '已保存。点击「重新平衡」刷新占比。'
  } catch (e: any) {
    message.value = `保存失败：${e.message}`
  } finally {
    busy.value = false
  }
}

async function removeRow(row: AllocationHolding) {
  if (!row.id) {
    holdings.value = holdings.value.filter((h) => h !== row)
    return
  }
  busy.value = true
  try {
    await deleteAllocationHolding(row.id)
    holdings.value = holdings.value.filter((h) => h.id !== row.id)
  } catch (e: any) {
    message.value = `删除失败：${e.message}`
  } finally {
    busy.value = false
  }
}

function addRow() {
  holdings.value.push({
    symbol: '', name: '', instrument_type: 'stock_a', asset_class: 'core', currency: 'CNY',
    quantity: 0, cost_price: 0, current_price: 0, manual_market_value: null, lock_price: false,
  })
}

async function doParse() {
  message.value = ''
  try {
    const res = await parseAllocationImport(importText.value)
    importRows.value = res.data.rows
    importWarnings.value = res.data.warnings
    message.value = `解析到 ${importRows.value.length} 条，请核对「标的类别 / 资产大类」后保存。`
  } catch (e: any) {
    message.value = `解析失败：${e.message}`
  }
}

async function onImagePicked(e: Event) {
  const input = e.target as HTMLInputElement
  const file = input.files?.[0]
  input.value = ''
  if (!file) return
  if (!file.type.startsWith('image/')) {
    message.value = '请选择图片文件（PNG / JPG / WEBP）'
    return
  }
  ocrBusy.value = true
  message.value = '正在识别截图…'
  try {
    const res = await ocrAllocationImage(file)
    importRows.value = res.data.rows
    importWarnings.value = res.data.warnings
    ocrRawText.value = res.data.raw_text || ''
    showImport.value = true
    if (!res.data.rows.length) {
      message.value = '未识别到证券代码，请把下方识别文本复制到「导入持仓」手工整理'
    } else {
      message.value = `识别到 ${res.data.rows.length} 条，请逐项核对后保存`
    }
    await nextTick()
    document.querySelector('.import-textarea')?.scrollIntoView({ behavior: 'smooth', block: 'center' })
  } catch (err: any) {
    message.value = `图片识别失败：${err.message}`
  } finally {
    ocrBusy.value = false
  }
}

async function confirmImport() {
  if (!importRows.value.length) return
  busy.value = true
  try {
    const clean = importRows.value.map((r) => ({
      symbol: r.symbol, name: r.name,
      instrument_type: r.instrument_type, asset_class: r.asset_class,
      currency: r.currency || 'CNY',
      quantity: Number(r.quantity), cost_price: Number(r.cost_price),
      current_price: Number(r.current_price) || 0,
      manual_market_value: r.manual_market_value ? Number(r.manual_market_value) : null,
      note: r.note,
    }))
    const res = await bulkSaveAllocationHoldings(clean)
    holdings.value = res.data
    showImport.value = false
    importRows.value = []
    message.value = `已导入 ${clean.length} 条持仓，正在抓取行情并计算…`
    await recalc(true)
  } catch (e: any) {
    message.value = `导入失败：${e.message}`
  } finally {
    busy.value = false
  }
}

async function ack(sig: AllocationSignal, status: string) {
  try {
    await setAllocationSignalStatus(sig.id, status)
    signals.value = await fetchAllocationSignals(50).then((r) => r.data)
  } catch (e: any) {
    message.value = `操作失败：${e.message}`
  }
}

const sampleText = `代码\t名称\t数量\t成本价\t类型\t大类
600519\t贵州茅台\t100\t1600\t股票\t核心底仓
900948\t伊泰B股\t1000\t1.20\tB股\t核心底仓
510300\t沪深300ETF\t10000\t4.00\tETF\t核心底仓
518880\t黄金ETF\t5000\t5.20\tETF\t黄金
110022\t易方达消费行业\t3000\t3.10\t场外基金\t卫星进攻
511010\t国债ETF\t2000\t110.00\tETF\t债券`

async function autoRefreshIfStale() {
  // 每个自然日首次打开页面自动刷新一次行情，避免表格长期挂在隔夜快照上。
  // 只刷新行情并重拉持仓，不触发调仓重算/落库；失败时保留旧数据，用户仍可手动刷新。
  const d = new Date()
  const today = `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`
  if (localStorage.getItem('cf_allocation_quote_date') === today) {
    return
  }
  try {
    await refreshAllocationPrices()
    const h = await fetchAllocationHoldings()
    holdings.value = h.data
    localStorage.setItem('cf_allocation_quote_date', today)
  } catch (e: any) {
    console.warn('auto refresh quotes failed:', e?.message || e)
  }
}

onMounted(async () => {
  await loadAll()
  await autoRefreshIfStale()
})
</script>

<template>
  <div class="allocation-page">
    <div class="page-head">
      <div>
        <h1>资产配置 · 动态平衡</h1>
        <p class="sub">四类资产目标区间 + ±阈值自动触发调仓信号。覆盖 A股 / B股 / 场内ETF / 场外基金 / 黄金 / 债券。</p>
      </div>
      <div class="head-actions">
        <button class="btn-secondary" :disabled="loading" @click="showImport = !showImport">
          {{ showImport ? '收起导入' : '导入持仓' }}
        </button>
        <button class="btn-secondary" :disabled="busy" @click="refreshPrices">刷新行情</button>
        <button class="btn-primary" :disabled="busy" @click="recalc(true)">
          {{ busy ? '计算中…' : '重新平衡' }}
        </button>
      </div>
    </div>

    <p v-if="message" class="notice">{{ message }}</p>

    <!-- 宏观配置信号 + A股巴菲特指标（与仪表盘共用同一组件） -->
    <MacroSignalPanel />

    <!-- 目标配置 -->
    <section class="card section">
      <div class="section-head">
        <h2>目标配置</h2>
        <span class="hint">中枢 = (下限 + 上限) / 2；偏离单位：百分点</span>
      </div>
      <div class="config-grid">
        <div v-for="cls in options?.classes || []" :key="cls.key" class="config-item">
          <div class="config-title" :style="{ color: CLASS_COLORS[cls.key] }">{{ cls.label }}</div>
          <div class="config-fields">
            <label>下限<input v-model.number="configDraft[`${cls.key}_min`]" type="number" step="0.5" min="0" max="100" />%</label>
            <label>上限<input v-model.number="configDraft[`${cls.key}_max`]" type="number" step="0.5" min="0" max="100" />%</label>
          </div>
          <label class="proxy">参考标的
            <input v-model="configDraft.proxies[cls.key]" type="text" :placeholder="cls.default_proxy" />
          </label>
        </div>
        <div class="config-item threshold-item">
          <div class="config-title">偏离阈值</div>
          <div class="config-fields">
            <label>± <input v-model.number="configDraft.deviation_threshold" type="number" step="0.5" min="0.1" max="50" /> 个百分点</label>
          </div>
          <p class="micro">超过（严格大于）阈值才触发信号；等于阈值仅提示「接近边界」。</p>
        </div>
      </div>
      <button class="btn-primary" :disabled="busy" @click="saveConfig">保存配置</button>
    </section>

    <!-- 导入面板 -->
    <section v-if="showImport" class="card section">
      <div class="section-head">
        <h2>导入持仓</h2>
        <button class="link-btn" @click="importText = sampleText">填入示例</button>
      </div>
      <p class="hint">{{ options?.import_hint }}</p>
      <textarea v-model="importText" rows="7" class="import-textarea"
        placeholder="每行一条：代码  名称  数量  成本价  类型  大类"></textarea>
      <button class="btn-secondary" :disabled="busy" @click="doParse">解析预览</button>

      <div v-if="ocrRawText" class="ocr-raw">
        <p class="micro">图片识别原文（供核对，可直接改到上方文本框再解析）</p>
        <pre>{{ ocrRawText }}</pre>
      </div>

      <div v-if="importRows.length" class="preview-wrap">
        <p class="micro">带「?」的是自动猜测结果，可直接改下拉框。</p>
        <div class="table-scroll">
          <table>
            <thead>
              <tr>
                <th>行</th><th>代码</th><th>名称</th><th>标的类别</th><th>资产大类</th>
                <th>数量</th><th>成本价</th><th>现价</th><th>手填市值</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="row in importRows" :key="row.row">
                <td>{{ row.row }}</td>
                <td>{{ row.symbol }}</td>
                <td><input v-model="row.name" type="text" class="cell-input wide" /></td>
                <td>
                  <select v-model="row.instrument_type" class="cell-select">
                    <option v-for="it in options?.instruments || []" :key="it.key" :value="it.key">
                      {{ it.label }}{{ row.guessed_type && it.key === row.instrument_type ? ' ?' : '' }}
                    </option>
                  </select>
                </td>
                <td>
                  <select v-model="row.asset_class" class="cell-select">
                    <option v-for="cl in options?.classes || []" :key="cl.key" :value="cl.key">
                      {{ cl.label }}{{ row.guessed_class && cl.key === row.asset_class ? ' ?' : '' }}
                    </option>
                  </select>
                </td>
                <td><input v-model.number="row.quantity" type="number" class="cell-input" /></td>
                <td><input v-model.number="row.cost_price" type="number" step="0.0001" class="cell-input" /></td>
                <td><input v-model.number="row.current_price" type="number" step="0.0001" class="cell-input" /></td>
                <td><input v-model.number="row.manual_market_value" type="number" class="cell-input" /></td>
              </tr>
            </tbody>
          </table>
        </div>
        <p v-for="w in importWarnings" :key="w" class="warn">{{ w }}</p>
        <button class="btn-primary" :disabled="busy" @click="confirmImport">确认导入并计算</button>
      </div>
    </section>

    <!-- 概览 -->
    <section v-if="result" class="card section">
      <div class="section-head">
        <h2>当前配置</h2>
        <span class="hint">
          总资产 {{ fmtMoney(result.total_value) }} ·
          {{ result.calculated_at }} ·
          {{ result.from_snapshot ? '历史快照' : '实时计算' }}
        </span>
      </div>
      <div class="daily-summary">
        <div class="daily-main">
          <span class="daily-label">当日盈亏</span>
          <strong class="daily-amount" :class="dailyClass(result.total_daily_pnl)">
            {{ fmtSignedMoney(result.total_daily_pnl) }}
          </strong>
          <span class="daily-rate" :class="dailyClass(result.total_daily_pnl)">
            {{ fmtSignedPct(result.total_daily_pct) }}
          </span>
        </div>
        <div class="daily-main">
          <span class="daily-label">持有收益（累计）</span>
          <strong class="daily-amount" :class="dailyClass(holdingPnlTotal)">
            {{ fmtSignedMoney(holdingPnlTotal) }}
          </strong>
          <span class="daily-rate" :class="dailyClass(holdingPnlTotal)">
            {{ fmtSignedPct(holdingPnlPct) }}
          </span>
        </div>
        <span class="hint">{{ result.daily_covered ?? 0 }}/{{ result.daily_count ?? 0 }} 条持仓参与当日计算</span>
      </div>
      <div v-if="result.daily_newest_date" class="data-freshness"
        :class="{ stale: (result.daily_stale_count ?? 0) > 0 }">
        <template v-if="(result.daily_stale_count ?? 0) > 0">
          ⚠ 数据截至 {{ result.daily_newest_date }}<template v-if="result.daily_oldest_date && result.daily_oldest_date !== result.daily_newest_date"> ~ {{ result.daily_oldest_date }}</template>，
          {{ result.daily_stale_count }} 条非今日行情 — 上方「当日盈亏」不是完整的今日收益，请先点「刷新行情」。
        </template>
        <template v-else>
          ✓ 行情已更新至 {{ result.daily_newest_date }}（今日）
        </template>
      </div>
      <div class="stack-bar">
        <div v-for="c in result.classes" :key="c.asset_class"
          class="stack-seg" :style="{ width: `${Math.max(0, c.pct)}%`, background: CLASS_COLORS[c.asset_class] }"
          :title="`${c.class_label} ${fmtPct(c.pct)}`"></div>
      </div>
      <div class="class-grid">
        <div v-for="c in result.classes" :key="c.asset_class" class="class-card"
          :class="`status-${c.status}`">
          <div class="class-card-head">
            <span class="dot" :style="{ background: CLASS_COLORS[c.asset_class] }"></span>
            <strong>{{ c.class_label }}</strong>
            <span class="badge" :class="c.status === 'alert' ? 'badge-up' : c.status === 'watch' ? 'badge-warn' : 'badge-ok'">
              {{ statusText(c.status) }}
            </span>
          </div>
          <div class="big-pct">{{ fmtPct(c.pct) }}</div>
          <div class="class-meta">
            <span>目标 {{ fmtPct(c.range_min, 1) }}–{{ fmtPct(c.range_max, 1) }}（中枢 {{ fmtPct(c.target, 1) }}）</span>
            <span :class="c.deviation_pp > 0 ? 'up' : c.deviation_pp < 0 ? 'down' : ''">{{ fmtDev(c.deviation_pp) }}</span>
          </div>
          <div class="gauge">
            <div class="gauge-band" :style="{ left: gauge(c).bandLeft, width: gauge(c).bandWidth }"></div>
            <div class="gauge-marker" :style="{ left: gauge(c).markerLeft, background: CLASS_COLORS[c.asset_class] }"></div>
          </div>
          <div class="class-foot">
            <span>{{ fmtMoney(c.value) }} · {{ c.holding_count }} 条持仓</span>
            <span v-if="c.status === 'alert'">{{ c.action === 'sell' ? '建议减' : '建议加' }} {{ fmtMoney(c.amount) }}</span>
          </div>
          <div v-if="c.daily_covered" class="class-daily">
            <span>当日</span>
            <strong :class="dailyClass(c.daily_pnl)">{{ fmtSignedMoney(c.daily_pnl) }}</strong>
            <span :class="dailyClass(c.daily_pnl)">{{ fmtSignedPct(c.daily_pct) }}</span>
            <span class="hint">（{{ c.daily_covered }}/{{ c.daily_count }} 条）</span>
          </div>
        </div>
      </div>
      <p class="micro">{{ result.note }}</p>
      <p v-if="result.daily_note" class="micro">{{ result.daily_note }}</p>
    </section>

    <!-- 调仓信号 -->
    <section v-if="result && result.triggered_count" class="card section alert-section">
      <div class="section-head">
        <h2>调仓信号（{{ result.triggered_count }}）</h2>
        <span class="hint">金额 = 回到中枢所需；已按类内规则拆到具体标的</span>
      </div>
      <div v-for="t in result.triggered" :key="t.asset_class" class="signal-block">
        <div class="signal-head">
          <strong :style="{ color: t.direction === 'sell' ? 'var(--color-up)' : 'var(--color-down)' }">
            {{ t.class_label }} · {{ t.direction === 'sell' ? '超配减仓' : '低配加仓' }}
          </strong>
          <span>实际 {{ fmtPct(t.current_pct) }} / 目标 {{ fmtPct(t.target_pct, 1) }} · 偏离 {{ fmtDev(t.deviation_pp) }}</span>
          <span class="signal-amount">{{ fmtMoney(t.amount) }}</span>
        </div>
        <table>
          <thead>
            <tr><th>动作</th><th>标的</th><th>名称</th><th>金额</th><th>估股数/份额</th><th>现价</th><th>依据</th></tr>
          </thead>
          <tbody>
            <tr v-for="(s, i) in t.suggestions" :key="i">
              <td>{{ s.action === 'reduce' ? '减仓' : '加仓' }}</td>
              <td>{{ s.symbol || '—' }}</td>
              <td>{{ s.name || '—' }}</td>
              <td>{{ fmtMoney(s.amount) }}</td>
              <td>{{ s.quantity ? s.quantity.toLocaleString('zh-CN') : '—' }}</td>
              <td>{{ s.current_price ? s.current_price.toFixed(4) : '—' }}</td>
              <td class="reason">{{ s.reason }}</td>
            </tr>
          </tbody>
        </table>
      </div>
    </section>

    <!-- 持仓明细 -->
    <section class="card section">
      <div class="section-head">
        <h2>持仓明细（{{ holdings.length }}）</h2>
        <div class="row-actions">
          <input ref="fileInput" type="file" accept="image/*" class="hidden-file" @change="onImagePicked" />
          <button class="btn-secondary" :disabled="busy || ocrBusy" @click="fileInput?.click()">
            {{ ocrBusy ? '识别中…' : '📷 图片导入' }}
          </button>
          <button class="btn-secondary" :disabled="busy" @click="addRow">+ 新增一行</button>
        </div>
      </div>
      <div class="table-scroll">
        <table>
          <thead>
            <tr>
              <th>代码</th><th>名称</th><th>标的类别</th><th>资产大类</th>
              <th>数量/份额</th><th>币种</th><th>成本价</th><th>现价</th><th>市值(¥)</th>
              <th title="个股为自身 PE 历史分位；基金为所跟踪指数的 PE 分位，越低越便宜">PE分位</th>
              <th>持有收益(¥)</th><th>当日盈亏(¥)</th>
              <th>手填市值</th><th>锁定价格</th><th>来源</th><th></th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="(h, idx) in holdings" :key="h.id || `new-${idx}`">
              <td><input v-model="h.symbol" type="text" class="cell-input" /></td>
              <td><input v-model="h.name" type="text" class="cell-input wide" /></td>
              <td>
                <select v-model="h.instrument_type" class="cell-select">
                  <option v-for="it in options?.instruments || []" :key="it.key" :value="it.key">{{ it.label }}</option>
                </select>
              </td>
              <td>
                <select v-model="h.asset_class" class="cell-select">
                  <option v-for="cl in options?.classes || []" :key="cl.key" :value="cl.key">{{ cl.label }}</option>
                </select>
              </td>
              <td><input v-model.number="h.quantity" type="number" step="any" class="cell-input" /></td>
              <td :title="h.currency === 'USD' ? `汇率 ${h.fx_rate || '—'}（${h.fx_rate_date || '刷新时抓取'}）` : ''">
                <select v-model="h.currency" class="cell-select">
                  <option value="CNY">CNY</option><option value="USD">USD</option>
                </select>
              </td>
              <td><input v-model.number="h.cost_price" type="number" step="any" class="cell-input" /></td>
              <td><input v-model.number="h.current_price" type="number" step="any" class="cell-input" /></td>
              <td class="num" :title="h.currency === 'USD' ? `${h.quantity} × ${h.current_price} USD × ${h.fx_rate || '汇率'}` : ''">
                {{ fmtMoney(h.market_value) }}
              </td>
              <td class="num pe-cell" :title="peCell(h).tip">
                <template v-if="h.pe_percentile != null">
                  <span class="pe-chip" :class="`pe-${peCell(h).tone}`">{{ peCell(h).text }}</span>
                  <div class="micro" :class="`pe-${peCell(h).tone}`">{{ h.pe_level }}</div>
                </template>
                <span v-else class="hint" :title="peCell(h).tip">—</span>
              </td>
              <td class="num" :title="h.cost_price > 0
                ? '成本 ' + h.cost_price + ' × ' + h.quantity + ' ' + (h.currency || 'CNY') + (h.currency === 'USD' ? ' × 汇率 ' + (h.fx_rate || '—') : '')
                : '缺少成本价，无法计算持有收益'">
                <template v-if="h.pnl !== null && h.pnl !== undefined">
                  <span :class="dailyClass(h.pnl)">{{ fmtSignedMoney(h.pnl) }}</span>
                  <div class="micro" :class="dailyClass(h.pnl)">{{ fmtSignedPct(h.pnl_pct) }}</div>
                </template>
                <span v-else class="hint">—</span>
              </td>
              <td class="num" :title="h.daily_basis || ''">
                <template v-if="h.daily_pnl !== null && h.daily_pnl !== undefined">
                  <span :class="dailyClass(h.daily_pnl)">{{ fmtSignedMoney(h.daily_pnl) }}</span>
                  <div class="micro" :class="dailyClass(h.daily_pnl)">{{ fmtSignedPct(h.daily_pct) }}</div>
                  <div v-if="h.daily_data_date" class="micro data-date"
                    :class="{ stale: (h.daily_data_age ?? 0) > 0 }">
                    {{ shortDate(h.daily_data_date) }}{{ (h.daily_basis || '').includes('估值') ? ' 估值' : ' 净值/收盘' }}
                  </div>
                </template>
                <span v-else class="hint">—</span>
              </td>
              <td><input v-model.number="h.manual_market_value" type="number" step="any" class="cell-input" placeholder="自动" /></td>
              <td><input v-model="h.lock_price" type="checkbox" /></td>
              <td class="source">{{ h.price_source || 'manual' }}</td>
              <td class="row-actions">
                <button class="link-btn" :disabled="busy" @click="saveRow(h)">保存</button>
                <button class="link-btn danger" :disabled="busy" @click="removeRow(h)">删</button>
              </td>
            </tr>
            <tr v-if="!holdings.length">
              <td colspan="16" class="empty">还没有持仓。点「导入持仓」粘贴券商 / 基金账单，或手动新增一行。</td>
            </tr>
          </tbody>
          <tfoot v-if="holdings.length">
            <tr>
              <td colspan="9" class="total-label">合计（{{ holdings.length }} 条）</td>
              <td class="num">{{ fmtMoney(totalValue) }}</td>
              <td class="num" :class="dailyClass(holdingPnlTotal)">{{ fmtSignedMoney(holdingPnlTotal) }}</td>
              <td class="num" :class="dailyClass(dailyPnlTotal)">{{ fmtSignedMoney(dailyPnlTotal) }}</td>
              <td colspan="4"></td>
            </tr>
          </tfoot>
        </table>
      </div>
      <p class="micro">持有收益 = 市值 − 成本市值（USD 持仓的成本与市值按同一汇率折算）；成本价缺失的行显示「—」，不纳入合计。市值 / 当日盈亏均按人民币汇总：USD 持仓用「数量 × 美元价 × 汇率」，汇率在刷新行情时抓取并落库，鼠标悬停币种可看当日汇率。手填市值 &gt; 0 时优先，且视为已折人民币；锁定价格会跳过刷新。当日盈亏基准：股票/ETF 为上一交易日收盘价；场外基金当天净值已披露用净值之差，未披露用其跟踪 ETF 当日涨跌估算（悬停「当日盈亏」可看口径）。每笔盈亏下方的日期是「算到哪一天」——显示橙色即行情未刷新到今日，点上方「刷新行情」后再看；估值只用于当日盈亏展示，不参与市值与调仓信号。</p>
    </section>

    <!-- 信号历史 -->
    <section class="card section">
      <div class="section-head"><h2>信号历史</h2></div>
      <div class="table-scroll">
        <table>
          <thead>
            <tr><th>时间</th><th>资产</th><th>方向</th><th>偏离</th><th>金额</th><th>状态</th><th></th></tr>
          </thead>
          <tbody>
            <tr v-for="s in signals" :key="s.id">
              <td>{{ s.created_at }}</td>
              <td>{{ s.class_label }}</td>
              <td>{{ s.direction === 'sell' ? '减仓' : '加仓' }}</td>
              <td :class="s.deviation_pp > 0 ? 'up' : 'down'">{{ fmtDev(s.deviation_pp) }}</td>
              <td>{{ fmtMoney(s.amount) }}</td>
              <td>{{ s.status }}</td>
              <td class="row-actions">
                <button v-if="s.status === 'open'" class="link-btn" @click="ack(s, 'acknowledged')">已处理</button>
                <button v-if="s.status === 'open'" class="link-btn" @click="ack(s, 'dismissed')">忽略</button>
              </td>
            </tr>
            <tr v-if="!signals.length"><td colspan="7" class="empty">暂无信号。</td></tr>
          </tbody>
        </table>
      </div>
    </section>
  </div>
</template>

<style scoped>
.allocation-page { display: flex; flex-direction: column; gap: var(--space-lg); }
.page-head { display: flex; justify-content: space-between; align-items: flex-start; gap: var(--space-md); flex-wrap: wrap; }
h1 { font-size: 22px; margin-bottom: 4px; }
h2 { font-size: 16px; }
.sub, .hint, .micro { color: var(--text-secondary); font-size: 13px; }
.sub { max-width: 760px; line-height: 1.6; }
.micro { line-height: 1.6; margin-top: 6px; }
.head-actions { display: flex; gap: var(--space-sm); flex-wrap: wrap; }
.notice { padding: 10px 14px; border-radius: 6px; background: #e6f4ff; color: #0958d9; font-size: 13px; }
.section-head { display: flex; justify-content: space-between; align-items: center; gap: var(--space-md); margin-bottom: var(--space-md); flex-wrap: wrap; }
.link-btn { background: transparent; color: var(--color-primary); padding: 2px 6px; font-size: 13px; }
.link-btn.danger { color: var(--color-up); }
.warn { color: #d46b08; font-size: 13px; margin-top: 4px; }

.config-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(230px, 1fr)); gap: var(--space-md); margin-bottom: var(--space-md); }
.config-item { border: 1px solid var(--border-color); border-radius: 8px; padding: var(--space-md); }
.config-title { font-weight: 600; margin-bottom: 10px; }
.config-fields { display: flex; gap: 10px; flex-wrap: wrap; }
.config-fields label, .proxy { display: flex; align-items: center; gap: 6px; font-size: 13px; color: var(--text-secondary); }
.config-fields input { width: 72px; padding: 5px 8px; }
.proxy { margin-top: 10px; }
.proxy input { flex: 1; min-width: 0; padding: 5px 8px; }
.threshold-item .config-fields input { width: 90px; }

.import-textarea { width: 100%; resize: vertical; font-family: ui-monospace, Consolas, monospace; margin: var(--space-sm) 0; font-size: 13px; }
.preview-wrap { margin-top: var(--space-md); border-top: 1px solid var(--border-color); padding-top: var(--space-md); }
.row-actions { display: flex; gap: var(--space-sm); flex-wrap: wrap; align-items: center; }
.hidden-file { display: none; }
.ocr-raw { border: 1px dashed var(--border-color); border-radius: 6px; padding: 8px 10px; margin-top: var(--space-sm); background: var(--bg-color, #fafafa); }
.ocr-raw pre { margin: 4px 0 0; font-family: ui-monospace, Consolas, monospace; font-size: 12px; line-height: 1.5; max-height: 150px; overflow: auto; white-space: pre-wrap; word-break: break-all; }

.stack-bar { display: flex; height: 18px; border-radius: 9px; overflow: hidden; margin-bottom: var(--space-lg); background: var(--border-color); }
.stack-seg { transition: width .3s ease; }
.class-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(240px, 1fr)); gap: var(--space-md); }
.class-card { border: 1px solid var(--border-color); border-left-width: 4px; border-radius: 8px; padding: var(--space-md); }
.class-card.status-alert { border-left-color: var(--color-up); }
.class-card.status-watch { border-left-color: #fa8c16; }
.class-card.status-ok { border-left-color: var(--color-down); }
.class-card-head { display: flex; align-items: center; gap: 8px; }
.class-card-head .badge { margin-left: auto; }
.dot { width: 9px; height: 9px; border-radius: 50%; flex: none; }
.big-pct { font-size: 30px; font-weight: 700; margin: 10px 0 4px; }

.daily-summary { display: flex; justify-content: space-between; align-items: center; gap: var(--space-md); padding: 10px 14px; margin-bottom: 0; border: 1px solid var(--border-color); border-radius: 8px 8px 0 0; background: rgba(127,127,127,.04); flex-wrap: wrap; }
.data-freshness { font-size: 12px; padding: 7px 14px; margin-bottom: var(--space-md); border: 1px solid var(--border-color); border-top: 0; border-radius: 0 0 8px 8px; color: #389e0d; background: #f6ffed; }
.data-freshness.stale { color: #d46b08; background: #fff7e6; border-color: #ffd591; }
.data-date { opacity: .75; font-size: 11px; }
.data-date.stale { color: #d46b08; opacity: 1; font-weight: 600; }
.daily-main { display: flex; align-items: baseline; gap: 10px; }
.daily-label { font-size: 13px; color: var(--text-secondary); }
.daily-amount { font-size: 22px; }
.daily-rate { font-size: 15px; font-weight: 600; }
.class-daily { display: flex; align-items: center; gap: 6px; margin-top: 8px; padding-top: 8px; border-top: 1px dashed var(--border-color); font-size: 12px; flex-wrap: wrap; }
.class-daily .hint { margin-left: auto; }
.class-meta, .class-foot { display: flex; justify-content: space-between; gap: 8px; font-size: 12px; color: var(--text-secondary); flex-wrap: wrap; }
.class-foot { margin-top: 10px; }
.badge-up { background: #fff1f0; color: var(--color-up); }
.badge-warn { background: #fff7e6; color: #d46b08; }
.badge-ok { background: #f6ffed; color: var(--color-down); }
[data-theme='dark'] .badge-up { background: #450a0a; }
[data-theme='dark'] .badge-warn { background: #462b00; }
[data-theme='dark'] .badge-ok { background: #052e16; }
/* PE 分位：个股自身分位 / 基金跟踪指数分位，越低越便宜 */
.pe-cell { white-space: nowrap; }
.pe-chip {
  display: inline-block;
  padding: 0 6px;
  border-radius: 4px;
  font-size: 12px;
  font-weight: 600;
  line-height: 18px;
  background: color-mix(in srgb, currentColor 12%, transparent);
  border: 1px solid color-mix(in srgb, currentColor 32%, transparent);
}
.pe-low { color: #389e0d; }
.pe-mid { color: var(--text-secondary); }
.pe-high { color: #d46b08; }
.pe-over { color: #cf1322; }
.pe-na { color: var(--text-secondary); background: transparent; border-color: transparent; font-weight: 400; }
[data-theme='dark'] .pe-low { color: #73d13d; }
[data-theme='dark'] .pe-mid { color: #c9cdd4; }
[data-theme='dark'] .pe-high { color: #ffc53d; }
[data-theme='dark'] .pe-over { color: #ff7875; }

.up { color: var(--color-up); }
.down { color: var(--color-down); }

.gauge { position: relative; height: 8px; background: var(--border-color); border-radius: 4px; margin-top: 10px; }
.gauge-band { position: absolute; top: 0; height: 8px; background: rgba(24,144,255,.25); border-radius: 4px; }
.gauge-marker { position: absolute; top: -3px; width: 3px; height: 14px; border-radius: 2px; transform: translateX(-50%); }

.alert-section { border-color: var(--color-up); }
.signal-block { border-top: 1px solid var(--border-color); padding-top: var(--space-md); margin-top: var(--space-md); }
.signal-head { display: flex; gap: var(--space-md); align-items: center; flex-wrap: wrap; margin-bottom: 10px; font-size: 13px; }
.signal-amount { margin-left: auto; font-weight: 700; font-size: 15px; }

.table-scroll { overflow-x: auto; }
table { width: 100%; border-collapse: collapse; font-size: 13px; }
th, td { padding: 7px 8px; border-bottom: 1px solid var(--border-color); text-align: left; white-space: nowrap; }
th { color: var(--text-secondary); font-weight: 500; background: rgba(127,127,127,.05); }
td.reason { white-space: normal; min-width: 220px; color: var(--text-secondary); }
td.num { text-align: right; }
td.source { color: var(--text-secondary); font-size: 12px; }
tfoot td { border-top: 1px solid var(--border-color); border-bottom: none; font-weight: 600; background: rgba(127,127,127,.04); }
.total-label { color: var(--text-secondary); }
.row-actions { display: flex; gap: 4px; }
.cell-input, .cell-select { width: 86px; padding: 4px 6px; font-size: 13px; }
.cell-input.wide { width: 130px; }
.cell-select { width: 110px; }
.empty { text-align: center; color: var(--text-secondary); padding: 24px 0; }

@media (max-width: 768px) {
  .head-actions { width: 100%; }
  .head-actions button { flex: 1; }
}
</style>
