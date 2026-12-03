<script setup lang="ts">
/**
 * 归母净利润 TOP N 榜单（纯展示，不参与综合评分）。
 * 仪表盘内嵌与 /profit-top 独立页共用，limit 由调用方决定。
 */
import { onMounted, ref } from 'vue'
import { RouterLink } from 'vue-router'
import { fetchRankBoard, type RankBoardReport } from '@/api'

const props = withDefaults(defineProps<{ limit?: number }>(), { limit: 20 })

const board = ref<RankBoardReport | null>(null)
const reportDate = ref('')
const loading = ref(false)
const error = ref('')
let loadGen = 0

const fmtVal = (v: number | undefined | null) =>
  Number(v || 0).toLocaleString('zh-CN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })
const fmtMetric = (v: number | undefined | null) =>
  v == null ? '—' : Number(v).toFixed(2)
const fmtPct = (v: number | undefined | null) =>
  v == null ? '—' : `${Number(v).toFixed(2)}%`
const barWidth = (ratio: number | undefined | null) =>
  `${Math.max(2, Math.min(100, (Number(ratio) || 0) * 100))}%`
const fmtPe = (v: number | undefined | null) => v == null ? '—' : `${Number(v).toFixed(1)}%`
const peClass = (v: number | undefined | null) => {
  if (v == null) return ''
  if (v < 30) return 'pe-low'
  if (v >= 80) return 'pe-high'
  return ''
}
const fmtPrice = (v: number | undefined | null) => v == null ? '—' : Number(v).toFixed(2)
const fmtPb = (v: number | undefined | null) => v == null ? '—' : Number(v).toFixed(2)

async function load() {
  const gen = ++loadGen
  loading.value = true
  error.value = ''
  try {
    const { data } = await fetchRankBoard({
      metric: 'profit',
      report_date: reportDate.value || undefined,
      limit: props.limit,
    })
    if (gen !== loadGen) return
    board.value = data
  } catch (e: any) {
    if (gen !== loadGen) return
    error.value = `榜单加载失败：${e.message || e}`
  } finally {
    if (gen === loadGen) loading.value = false
  }
}

onMounted(load)
</script>

<template>
  <div class="board">
    <div class="board-bar">
      <p class="sub">
        {{ board?.report_label || '' }} · 归母净利润（报告期累计）· 共 {{ board?.total_count ?? 0 }} 家披露
        <span class="unit">单位：{{ board?.unit || '亿元' }}</span>
      </p>
      <div class="bar-actions">
        <label class="period-select">
          报告期
          <select v-model="reportDate" @change="load">
            <option value="">最新报告期</option>
            <option v-for="opt in board?.report_options || []" :key="opt.value" :value="opt.value">
              {{ opt.label }}
            </option>
          </select>
        </label>
        <button class="btn-secondary" :disabled="loading" @click="load">
          {{ loading ? '加载中…' : '刷新' }}
        </button>
      </div>
    </div>

    <p v-if="error" class="notice error">{{ error }}</p>

    <div class="board-scroll">
      <div class="rank-head">
        <span>#</span>
        <span>公司</span>
        <span class="bar-head">净利润占比</span>
        <span class="t-r" title="归母净利润（报告期累计），单位亿元">净利润</span>
        <span class="t-r" title="静态股息率：最近完整财年每股分红 ÷ 最新价（%）">股息率</span>
        <span class="t-r" title="净资产收益率（报告期累计，%）">ROE</span>
        <span class="t-r" title="每股经营现金流量（元/股，报告期累计）">经营现金流</span>
        <span class="t-r" title="销售毛利率（%）">毛利率</span>
        <span class="t-r" title="资产负债率（%）">负债率</span>
        <span class="t-r" title="最新价（元）">最新价</span>
        <span class="t-r" title="市净率 PB = 股价 ÷ 每股净资产">市净率</span>
        <span class="t-r" title="PE 历史百分位，越低越便宜">PE分位</span>
      </div>

      <div v-if="board?.items?.length" class="rank-list">
        <div
          v-for="it in board.items"
          :key="it.code"
          class="rank-row"
          :class="{ top3: it.rank <= 3 }"
        >
          <span class="rank" :class="`rank-${it.rank}`">{{ it.rank }}</span>
          <div class="company">
            <RouterLink :to="`/chart/${it.symbol}`" class="name">{{ it.name }}</RouterLink>
            <span class="industry">{{ it.code }}<template v-if="it.industry"> · {{ it.industry }}</template></span>
          </div>
          <div class="bar-track">
            <div class="bar-fill" :style="{ width: barWidth(it.bar_ratio) }"></div>
          </div>
          <span class="value">{{ fmtVal(it.value) }}</span>
          <span class="metric" :title="it.div_fy ? `静态股息率：FY${it.div_fy} 每股分红 ÷ 最新价` : '静态股息率：最近完整财年每股分红 ÷ 最新价'">{{ fmtPct(it.dividend_yield) }}</span>
          <span class="metric" title="净资产收益率">{{ fmtPct(it.roe) }}</span>
          <span class="metric" title="每股经营现金流量（元/股）">{{ fmtMetric(it.ocf_per_share) }}</span>
          <span class="metric" title="销售毛利率">{{ fmtPct(it.gross_margin) }}</span>
          <span class="metric" title="资产负债率">{{ fmtPct(it.debt_ratio) }}</span>
          <span class="price" :title="`最新价 ${fmtPrice(it.price)} 元`">{{ fmtPrice(it.price) }}</span>
          <span class="metric" title="市净率 PB = 股价 ÷ 每股净资产">{{ fmtPb(it.pb) }}</span>
          <span
            class="pe"
            :class="peClass(it.pe_percentile)"
            :title="`PE 历史百分位 ${fmtPe(it.pe_percentile)}（越低越便宜）`"
          >
            {{ fmtPe(it.pe_percentile) }}
          </span>
        </div>
      </div>
      <p v-else class="empty">{{ loading ? '加载中…' : (board?.note || '暂无数据') }}</p>
    </div>
    <p class="micro">
      {{ board?.note || '' }}
      ROE / 经营现金流 / 毛利率 / 负债率为同一报告期的东财披露原值：经营现金流为「每股经营现金流量」（元/股），
      银行等金融企业通常不披露销售毛利率，缺失显示「—」；资产负债率来自同报告期资产负债表。
      最新价 / 市净率 / PE 分位 / 股息率来自估值库与行情：市净率 = 股价 ÷ 每股净资产，PE 分位越低越便宜，股息率为最近完整财年每股分红 ÷ 最新价；缺失显示「—」。
      本榜为纯展示，不参与综合评分。
    </p>
  </div>
</template>

<style scoped>
.board {
  --cols: 26px minmax(96px, 150px) minmax(60px, 1fr) 84px 62px 58px 82px 58px 62px 58px 54px 56px;
  min-width: 0;
}
.board-bar {
  display: flex;
  justify-content: space-between;
  align-items: center;
  gap: var(--space-md);
  flex-wrap: wrap;
  margin-bottom: var(--space-sm);
}
.sub { color: var(--text-secondary); font-size: 12px; line-height: 1.6; margin: 0; }
.unit { margin-left: 8px; color: var(--text-secondary); }
.bar-actions { display: flex; gap: var(--space-sm); align-items: center; flex-wrap: wrap; }
.period-select { display: flex; align-items: center; gap: 6px; font-size: 13px; color: var(--text-secondary); }
.period-select select { padding: 5px 8px; min-width: 130px; }
.notice { padding: 10px 14px; border-radius: 6px; background: #e6f4ff; color: #0958d9; font-size: 13px; }
.notice.error { background: #fff1f0; color: #cf1322; }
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
.board-scroll { overflow-x: auto; }
.rank-head, .rank-row {
  display: grid;
  grid-template-columns: var(--cols);
  align-items: center;
  gap: 8px;
  min-width: 874px;
}
.rank-head {
  padding: 0 8px 8px;
  border-bottom: 1px solid var(--border-color);
  font-size: 11px;
  color: var(--text-secondary);
  white-space: nowrap;
}
.rank-head .t-r { text-align: right; }
.bar-head { text-align: center; }
.rank-list { display: flex; flex-direction: column; gap: 4px; padding-top: 6px; }
.rank-row {
  padding: 5px 8px;
  border-radius: 6px;
  border: 1px solid transparent;
}
.rank-row:hover { background: rgba(127, 127, 127, .05); }
.rank-row.top3 {
  background: linear-gradient(90deg, rgba(250, 173, 20, .14), rgba(250, 173, 20, 0));
  border-color: rgba(250, 173, 20, .28);
}
.rank { font-size: 13px; font-weight: 600; color: var(--text-secondary); text-align: center; }
.rank-1, .rank-2, .rank-3 {
  display: inline-flex; align-items: center; justify-content: center;
  width: 22px; height: 22px; border-radius: 5px; color: #7a3e00; font-size: 12px;
  background: linear-gradient(135deg, #ffe7a3, #f5a623);
}
.company { min-width: 0; display: flex; align-items: baseline; gap: 6px; }
.name { font-weight: 600; font-size: 13px; color: var(--text-primary); text-decoration: none; white-space: nowrap; }
.name:hover { color: #d46b08; text-decoration: underline; }
.industry { font-size: 11px; color: var(--text-secondary); overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.bar-track { height: 20px; border-radius: 4px; background: rgba(127, 127, 127, .09); overflow: hidden; }
.bar-fill { height: 100%; border-radius: 4px; background: linear-gradient(90deg, #ffe7ba, #faad14); transition: width .35s ease; }
.top3 .bar-fill { background: linear-gradient(90deg, #ffd666, #d48806); }
.value { text-align: right; font-weight: 600; font-size: 13px; font-variant-numeric: tabular-nums; color: #d46b08; }
.metric, .price {
  text-align: right; font-size: 12px; font-variant-numeric: tabular-nums;
  color: var(--text-secondary); white-space: nowrap;
}
.pe {
  text-align: right; font-size: 11px; font-variant-numeric: tabular-nums;
  color: var(--text-secondary); padding: 1px 3px; border-radius: 3px; background: rgba(127, 127, 127, .08);
}
.pe-low { color: #389e0d; background: rgba(56, 158, 13, .1); }
.pe-high { color: #cf1322; background: rgba(207, 19, 34, .09); }
.micro { margin-top: 10px; line-height: 1.6; color: var(--text-secondary); font-size: 12px; }
.empty { text-align: center; color: var(--text-secondary); padding: 20px 0; }

@media (max-width: 1100px) {
  .board { --cols: 24px minmax(90px, 128px) minmax(50px, 1fr) 80px 58px 54px 76px 54px 58px 54px 50px 52px; }
  .rank-head, .rank-row { min-width: 812px; gap: 6px; }
}
@media (max-width: 760px) {
  .board { --cols: 24px minmax(88px, 116px) 74px 56px 52px 70px 52px 56px 50px 46px 48px; }
  .rank-head, .rank-row { min-width: 726px; gap: 5px; }
  .bar-track, .bar-head { display: none; }
  .industry { display: none; }
}
</style>
