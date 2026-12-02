<script setup lang="ts">
/**
 * 宏观配置信号 + A股巴菲特指标（含历史走势图）。
 *
 * 自加载：仪表盘与资产配置页共用同一份实现，避免两处各写一套阈值/文案。
 * 三个数据源独立降级：任一接口失败只让对应卡片显示"暂缺"，不清空其它卡片。
 */
import { onMounted, ref } from 'vue'
import MacroTrendChart from '@/components/MacroTrendChart.vue'
import {
  fetchAllocationMacroSignal,
  fetchBuffettIndicator,
  fetchMacroTrend,
  fetchMoneySupply,
  type AllocationMacroSignal,
  type BuffettIndicator,
  type MacroTrendResult,
  type MoneySupplyResult,
} from '@/api'

const macroSignal = ref<AllocationMacroSignal | null>(null)
const moneySupply = ref<MoneySupplyResult | null>(null)
const buffett = ref<BuffettIndicator | null>(null)
const macroTrend = ref<MacroTrendResult | null>(null)
const trendRange = ref('10y')
const trendLoading = ref(false)
const macroLoading = ref(false)

const fmtSignedPct = (v: number | undefined | null, digits = 2) => {
  const n = Number(v || 0)
  return `${n > 0 ? '+' : ''}${n.toFixed(digits)}%`
}

const quadrantAt = (macro: string, valuation: string) =>
  macroSignal.value?.quadrants?.find((q) => q.macro === macro && q.valuation === valuation)

async function loadTrend(range = trendRange.value) {
  trendLoading.value = true
  try {
    const res = await fetchMacroTrend(range)
    macroTrend.value = res.data
    trendRange.value = res.data.range
  } catch (e: any) {
    // 走势图是二次增强，失败不能影响上方的当日快照卡片
    console.warn('宏观走势加载失败', e)
  } finally {
    trendLoading.value = false
  }
}

async function loadMacro() {
  macroLoading.value = true
  try {
    const [sigRes, moneyRes, buffettRes] = await Promise.allSettled([
      fetchAllocationMacroSignal(),
      fetchMoneySupply(),
      fetchBuffettIndicator(),
    ])
    if (sigRes.status === 'fulfilled') macroSignal.value = sigRes.value.data
    else console.warn('二维配置信号加载失败', sigRes.reason)
    if (moneyRes.status === 'fulfilled') moneySupply.value = moneyRes.value.data
    else console.warn('货币供应加载失败', moneyRes.reason)
    if (buffettRes.status === 'fulfilled') buffett.value = buffettRes.value.data
    else console.warn('巴菲特指标加载失败', buffettRes.reason)
  } finally {
    macroLoading.value = false
  }
  // 走势图首屏抓取较慢（要拉十年国债与全A市值历史），放在快照之后单跑，不阻塞卡片渲染
  void loadTrend()
}

onMounted(loadMacro)
</script>

<template>
  <div class="macro-panel">
    <!-- 宏观配置信号：M1-M2 剪刀差 × 股债收益差 ERP -->
    <section class="card macro-section">
      <div class="section-head">
        <h2>宏观配置信号 <span class="hint">M1-M2 剪刀差 × 股债收益差 ERP</span></h2>
        <button class="link-btn" :disabled="macroLoading" @click="loadMacro">
          {{ macroLoading ? '加载中…' : '刷新指标' }}
        </button>
      </div>

      <div v-if="macroSignal" class="macro-body">
        <div class="macro-top">
          <div class="macro-metric">
            <div class="micro">M1-M2 剪刀差 · {{ macroSignal.scissors_month || '—' }}</div>
            <div class="macro-value" :class="(macroSignal.scissors ?? 0) > 0 ? 'up' : 'down'">
              {{ fmtSignedPct(macroSignal.scissors, 2) }}
            </div>
            <div class="micro">环比 {{ fmtSignedPct(macroSignal.scissors_delta, 2) }} · {{ macroSignal.macro_state }}</div>
          </div>
          <div class="macro-metric">
            <div class="micro">股债收益差 ERP · {{ macroSignal.pe_date || '—' }}</div>
            <div class="macro-value">{{ macroSignal.erp === null ? '—' : macroSignal.erp.toFixed(2) + 'pct' }}</div>
            <div class="micro">
              1/PE {{ macroSignal.pe ? (100 / macroSignal.pe).toFixed(2) : '—' }}
              − 国债 {{ macroSignal.bond_yield_10y === null ? '—' : macroSignal.bond_yield_10y.toFixed(2) + '%' }}
              · {{ macroSignal.valuation_level }}
              <div class="micro">分档：ERP ≥ {{ macroSignal.erp_cutoff }}pct 为高位（经验阈值，非历史分位）</div>
            </div>
          </div>
          <div class="macro-current" :class="`tone-${macroSignal.quadrant.tone}`">
            <div class="micro">当前象限 · {{ macroSignal.macro_detail }}</div>
            <div class="macro-quad-name">{{ macroSignal.quadrant.name }}</div>
            <div class="macro-quad-action">{{ macroSignal.quadrant.action }}</div>
            <div class="micro">{{ macroSignal.quadrant.detail }}</div>
          </div>
        </div>

        <div class="matrix-grid">
          <div class="matrix-corner micro">宏观 ＼ 估值</div>
          <div class="matrix-head">高位 · 股票便宜</div>
          <div class="matrix-head">低位 · 股票偏贵</div>
          <template v-for="mrow in [
            { key: '活化', label: '资金活化', sub: '剪刀差收窄 / 转正' },
            { key: '沉淀', label: '资金沉淀', sub: '剪刀差走扩' },
          ]" :key="mrow.key">
            <div class="matrix-rowhead">
              {{ mrow.label }}
              <div class="micro">{{ mrow.sub }}</div>
            </div>
            <div
              v-for="vcol in ['高位', '低位']"
              :key="mrow.key + vcol"
              class="matrix-cell"
              :class="[
                `tone-${quadrantAt(mrow.key, vcol)?.tone || 'muted'}`,
                { 'is-current': macroSignal.macro_state === mrow.key && macroSignal.valuation_state === vcol },
              ]"
            >
              <template v-if="quadrantAt(mrow.key, vcol)">
                <div class="cell-name">{{ quadrantAt(mrow.key, vcol)!.name }}</div>
                <div class="cell-action">{{ quadrantAt(mrow.key, vcol)!.action }}</div>
                <div class="micro">{{ quadrantAt(mrow.key, vcol)!.market }}</div>
              </template>
              <div v-else class="micro">—</div>
            </div>
          </template>
        </div>

        <div class="trend-block">
          <div class="trend-head">
            <span>股债收益差 ERP 走势</span>
            <span class="micro">
              {{ macroTrend?.erp.stat.first || '—' }} ~ {{ macroTrend?.erp.stat.last || '—' }}
              <template v-if="macroTrend?.stale"> · 数据源暂不可用，显示上次成功结果</template>
            </span>
          </div>
          <MacroTrendChart
            :points="macroTrend?.erp.points || []"
            :bands="macroTrend?.erp.bands || []"
            :ref-lines="macroTrend?.erp.ref_lines || []"
            :ranges="macroTrend?.ranges || []"
            :range="trendRange"
            unit="pct"
            color="#1677ff"
            :loading="trendLoading"
            @update:range="loadTrend"
          />
          <p v-if="macroTrend" class="micro macro-notes">{{ macroTrend.erp.note }}</p>
        </div>

        <p class="micro macro-notes">{{ macroSignal.notes.join(' ') }}</p>
        <p v-if="moneySupply" class="micro macro-notes">{{ moneySupply.caliber_note }}</p>
      </div>
      <p v-else class="hint">{{ macroLoading ? '宏观指标加载中…' : '宏观指标暂缺，稍后刷新重试。' }}</p>
    </section>

    <!-- A股巴菲特指标：沪深总市值 / 名义GDP(TTM) -->
    <section class="card macro-section">
      <div class="section-head">
        <h2>A股巴菲特指标 <span class="hint">沪深北总市值 / 名义GDP(TTM) · 仓位信号</span></h2>
      </div>
      <div v-if="buffett" class="macro-body">
        <div class="macro-top buffett-top">
          <div class="macro-metric">
            <div class="micro">巴菲特指标 · {{ buffett.market_date || '—' }}</div>
            <div class="macro-value" :class="buffett.ratio_pct != null && buffett.ratio_pct < buffett.low_cutoff ? 'up' : ''">
              {{ buffett.ratio_pct == null ? '—' : buffett.ratio_pct.toFixed(2) + '%' }}
            </div>
            <div class="micro">
              总市值 {{ buffett.market_cap_yi == null ? '—' : (buffett.market_cap_yi / 10000).toFixed(2) + '万亿' }}
              / GDP TTM {{ buffett.gdp_ttm_yi == null ? '—' : (buffett.gdp_ttm_yi / 10000).toFixed(2) + '万亿' }}
            </div>
            <div class="micro">
              沪 {{ buffett.market_breakdown_yi.sh == null ? '—' : (buffett.market_breakdown_yi.sh / 10000).toFixed(2) + '万亿' }}
              · 深 {{ buffett.market_breakdown_yi.sz == null ? '—' : (buffett.market_breakdown_yi.sz / 10000).toFixed(2) + '万亿' }}
              · 北 {{ buffett.market_breakdown_yi.bj == null ? '—' : (buffett.market_breakdown_yi.bj / 10000).toFixed(2) + '万亿' }}
              <span :class="buffett.market_coverage.complete ? '' : 'down'">（{{ buffett.market_coverage.fetched }}/3 家）</span>
            </div>
            <div class="micro">{{ buffett.level }} · {{ buffett.data_note }}</div>
            <div class="micro">{{ buffett.market_scope }}</div>
          </div>
          <div class="macro-current" :class="`tone-${buffett.signal.tone}`">
            <div class="micro">当前信号 · {{ buffett.level }}</div>
            <div class="macro-quad-name">{{ buffett.signal.name }}</div>
            <div class="macro-quad-action">{{ buffett.signal.action }}</div>
            <div class="micro">{{ buffett.signal.detail }}</div>
          </div>
        </div>
        <div class="buffett-scale">
          <div class="scale-band tone-hot"
            :class="{ 'is-current': buffett.ratio_pct != null && buffett.ratio_pct < buffett.low_cutoff }">
            <span>&lt; {{ buffett.low_cutoff }}%</span>
            <b>高仓位 / 满仓</b>
            <small>积极配置</small>
          </div>
          <div class="scale-band tone-calm"
            :class="{ 'is-current': buffett.ratio_pct != null && buffett.ratio_pct >= buffett.low_cutoff && buffett.ratio_pct <= buffett.high_cutoff }">
            <span>{{ buffett.low_cutoff }}% ~ {{ buffett.high_cutoff }}%</span>
            <b>中性仓位</b>
            <small>红利收息 + 结构性机会</small>
          </div>
          <div class="scale-band tone-warn"
            :class="{ 'is-current': buffett.ratio_pct != null && buffett.ratio_pct > buffett.high_cutoff }">
            <span>&gt; {{ buffett.high_cutoff }}%</span>
            <b>降仓 / 止盈</b>
            <small>逐步兑现利润</small>
          </div>
        </div>

        <div class="trend-block">
          <div class="trend-head">
            <span>巴菲特指标走势</span>
            <span class="micro">
              {{ macroTrend?.buffett.stat.first || '—' }} ~ {{ macroTrend?.buffett.stat.last || '—' }}
              <template v-if="macroTrend?.buffett.stat.min != null">
                · 区间 {{ macroTrend.buffett.stat.min }}% ~ {{ macroTrend.buffett.stat.max }}%
              </template>
            </span>
          </div>
          <MacroTrendChart
            :points="macroTrend?.buffett.points || []"
            :bands="macroTrend?.buffett.bands || []"
            :ref-lines="macroTrend?.buffett.ref_lines || []"
            :ranges="macroTrend?.ranges || []"
            :range="trendRange"
            unit="%"
            color="#722ed1"
            :loading="trendLoading"
            @update:range="loadTrend"
          />
          <p v-if="macroTrend" class="micro macro-notes">{{ macroTrend.buffett.note }}</p>
        </div>

        <p class="micro macro-notes">{{ buffett.note }}</p>
      </div>
      <p v-else class="hint">{{ macroLoading ? '巴菲特指标加载中…' : '巴菲特指标暂缺，稍后刷新重试。' }}</p>
    </section>
  </div>
</template>

<style scoped>
.macro-panel { display: flex; flex-direction: column; gap: var(--space-lg); }
h2 { font-size: 16px; }
.hint, .micro { color: var(--text-secondary); font-size: 13px; }
.micro { line-height: 1.6; margin-top: 6px; }
.section-head { display: flex; justify-content: space-between; align-items: center; gap: var(--space-md); margin-bottom: var(--space-md); flex-wrap: wrap; }
.link-btn { background: transparent; color: var(--color-primary); padding: 2px 6px; font-size: 13px; }
.macro-section .section-head { align-items: center; }
.macro-body { display: flex; flex-direction: column; gap: 10px; }
.macro-top { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 12px; }
.macro-metric, .macro-current { padding: 12px 14px; border-radius: 8px; border: 1px solid var(--border-color); background: rgba(127,127,127,.04); }
.macro-value { font-size: 24px; font-weight: 650; line-height: 1.25; margin: 4px 0 6px; }
.macro-quad-name { font-size: 17px; font-weight: 700; margin: 4px 0 2px; }
.macro-quad-action { font-size: 14px; font-weight: 600; margin-bottom: 4px; }
.tone-hot { background: #fff2f0 !important; border-color: #ffccc7 !important; color: #a8071a !important; }
.tone-warn { background: #fffbe6 !important; border-color: #ffe58f !important; color: #ad4e00 !important; }
.tone-calm { background: #e6f4ff !important; border-color: #91caff !important; color: #0958d9 !important; }
.tone-cold { background: #f6ffed !important; border-color: #b7eb8f !important; color: #237804 !important; }
.tone-muted { background: rgba(127,127,127,.06) !important; border-color: var(--border-color) !important; }
/* 深色主题：上面几档是浅色底 + 深字，直接搬过来会变成刺眼的白块，改成低透明度色染 + 亮字 */
[data-theme='dark'] .tone-hot { background: rgba(245,34,45,.14) !important; border-color: rgba(245,34,45,.45) !important; color: #ffa39e !important; }
[data-theme='dark'] .tone-warn { background: rgba(250,173,20,.14) !important; border-color: rgba(250,173,20,.42) !important; color: #ffd666 !important; }
[data-theme='dark'] .tone-calm { background: rgba(22,119,255,.16) !important; border-color: rgba(22,119,255,.45) !important; color: #91caff !important; }
[data-theme='dark'] .tone-cold { background: rgba(82,196,26,.14) !important; border-color: rgba(82,196,26,.42) !important; color: #95de64 !important; }
[data-theme='dark'] .tone-muted { background: rgba(255,255,255,.05) !important; }
.matrix-grid { display: grid; grid-template-columns: 130px repeat(2, minmax(0, 1fr)); gap: 6px; }
.matrix-corner, .matrix-head { padding: 8px; text-align: center; font-weight: 600; font-size: 13px; opacity: .75; }
.matrix-rowhead { padding: 10px; display: flex; flex-direction: column; justify-content: center; font-weight: 600; border: 1px solid var(--border-color); border-radius: 6px; }
.matrix-cell { padding: 10px 12px; border: 1px solid var(--border-color); border-radius: 6px; }
.matrix-cell.is-current { outline: 2px solid currentColor; outline-offset: -2px; }
.cell-name { font-weight: 700; font-size: 14px; }
.cell-action { font-weight: 600; font-size: 13px; margin: 2px 0; }
.macro-notes { margin: 2px 0 0; line-height: 1.6; }
.trend-block { border-top: 1px dashed var(--border-color); padding-top: 10px; }
.trend-head { display: flex; justify-content: space-between; align-items: baseline; gap: 10px; flex-wrap: wrap; font-size: 13px; font-weight: 600; }
.buffett-top { grid-template-columns: repeat(2, minmax(0, 1fr)); }
.buffett-scale { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 8px; }
.scale-band { padding: 10px 12px; border: 1px solid var(--border-color); border-radius: 8px; display: flex; flex-direction: column; gap: 2px; opacity: .72; }
.scale-band.is-current { opacity: 1; outline: 2px solid currentColor; outline-offset: -2px; }
.scale-band span { font-size: 12px; opacity: .85; }
.scale-band b { font-size: 14px; }
.scale-band small { font-size: 12px; opacity: .85; }
@media (max-width: 900px) {
  .macro-top { grid-template-columns: 1fr; }
  .buffett-top { grid-template-columns: 1fr; }
  .buffett-scale { grid-template-columns: 1fr; }
  .matrix-grid { grid-template-columns: 90px repeat(2, minmax(0, 1fr)); }
}
</style>
