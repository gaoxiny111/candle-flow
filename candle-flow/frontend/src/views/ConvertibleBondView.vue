<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import {
  fetchConvertibleBondScreen,
  type ConvertibleBondItem,
  type ConvertibleBondProfile,
  type ConvertibleBondReport,
} from '@/api'

const profile = ref<ConvertibleBondProfile>('standard')
const report = ref<ConvertibleBondReport | null>(null)
const loading = ref(false)
const error = ref('')
let loadGen = 0

const profiles: { value: ConvertibleBondProfile; label: string; desc: string }[] = [
  { value: 'standard', label: '标准档', desc: '价格<130 · 溢价<30% · 双低<130' },
  { value: 'strict', label: '严格档', desc: '价格<120 · 溢价<20% · 双低<120' },
  { value: 'loose', label: '宽松档', desc: '溢价<40% · 期限≥120天' },
]

const th = computed(() => report.value?.thresholds)
const rejectEntries = computed(() =>
  Object.entries(report.value?.stats.rejected || {}).sort((a, b) => b[1] - a[1]),
)
const totalRejected = computed(() =>
  rejectEntries.value.reduce((sum, [, count]) => sum + count, 0),
)

async function load(force = false) {
  const gen = ++loadGen
  loading.value = true
  error.value = ''
  try {
    const { data } = await fetchConvertibleBondScreen({
      profile: profile.value,
      refresh: force,
    })
    if (gen !== loadGen) return
    report.value = data
  } catch (e: any) {
    if (gen !== loadGen) return
    error.value = e?.message || String(e)
  } finally {
    if (gen === loadGen) loading.value = false
  }
}

function switchProfile(next: ConvertibleBondProfile) {
  if (profile.value === next) return
  profile.value = next
  load()
}

onMounted(() => load())

const fmt = (v: number | null | undefined, digits = 2) =>
  v == null ? '—' : Number(v).toFixed(digits)
const fmtPct = (v: number | null | undefined) =>
  v == null ? '—' : `${Number(v).toFixed(2)}%`
const fmtScale = (v: number | null | undefined) =>
  v == null ? '—' : `${Number(v).toFixed(2)}亿`
const fmtYears = (v: number | null | undefined) =>
  v == null ? '—' : `${Number(v).toFixed(2)}年`
const dlTone = (v: number | null | undefined) => {
  if (v == null) return ''
  if (v < 110) return 'excellent'
  if (v <= 130) return 'acceptable'
  return ''
}

const qualityCell = (it: ConvertibleBondItem) => {
  const q = it.stock_quality
  if (!q) return { text: '—', tone: 'na', tip: '未做正股基本面确认' }
  if (q.unverified) {
    return {
      text: '待确认',
      tone: 'warn',
      tip: q.reasons.join('；') || '财务数据缺失，未做自动过滤',
    }
  }
  const m = q.metrics || {}
  const np = m.net_profit_yi ?? null
  const ded = m.deduct_yi ?? null
  const roes = m.roe_recent || []
  const last = roes.length ? roes[roes.length - 1] : null
  const tipParts = [
    np != null ? `最近一期归母净利润 ${np} 亿` : null,
    ded != null ? `扣非 ${ded} 亿` : null,
    last ? `FY${last[0]} 加权ROE ${last[1]}%` : null,
  ].filter(Boolean)
  return {
    text: np != null ? `${np > 0 ? '盈利' : '亏损'} ${fmt(np, 1)}亿` :
      (last ? `ROE ${fmt(last[1], 1)}%` : '待确认'),
    tone: np != null && np > 0 ? 'ok' : 'warn',
    tip: tipParts.join(' · ') || '财务数据缺失',
  }
}
</script>

<template>
  <div class="cb-page">
    <div class="page-head">
      <div>
        <h1>可转债双低筛选</h1>
        <p class="perspective">下有债底保护 · 上有转股弹性 —— 低价 + 低溢价的平衡型配置</p>
        <p class="sub">
          截面 {{ report?.as_of || '—' }} · 全市场 {{ report?.stats.total ?? 0 }} 只 ·
          通过硬门槛 {{ report?.stats.passed ?? 0 }} 只 · 入选 {{ report?.stats.picked ?? 0 }} 只
          <span v-if="report?.stats.fundamental?.excluded" class="fund-excluded">
            · 正股基本面剔除 {{ report.stats.fundamental.excluded }} 只（伪双低）
          </span>
          <span v-if="report?.stale" class="stale">历史快照（当日取数失败，展示最近一次成功截面）</span>
        </p>
      </div>
      <div class="head-actions">
        <button class="btn-secondary" :disabled="loading" @click="load(true)">
          {{ loading ? '加载中…' : '强制刷新行情' }}
        </button>
      </div>
    </div>

    <div class="profile-bar">
      <button
        v-for="p in profiles"
        :key="p.value"
        class="profile-btn"
        :class="{ active: profile === p.value }"
        :disabled="loading"
        @click="switchProfile(p.value)"
      >
        <strong>{{ p.label }}</strong>
        <small>{{ p.desc }}</small>
      </button>
    </div>

    <p v-if="error" class="notice error">筛选失败：{{ error }}</p>
    <p v-else-if="loading && !report" class="notice">正在拉取全市场可转债截面…</p>

    <template v-if="report">
      <section class="card">
        <h2>
          当前生效阈值
          <span class="badge" :class="report.refreshed ? 'ok' : 'muted'">
            {{ report.refreshed ? '实时截面' : '缓存快照' }}
          </span>
        </h2>
        <div class="th-grid">
          <div><label>价格上限</label><b>≤ {{ fmt(th?.max_price) }} 元</b></div>
          <div><label>转股溢价率</label><b>&lt; {{ fmt(th?.max_premium) }}%</b></div>
          <div><label>双低值上限</label><b>≤ {{ fmt(th?.max_double_low) }}</b></div>
          <div><label>剩余规模</label><b>≥ {{ fmt(th?.min_scale_yi) }} 亿</b></div>
          <div><label>剩余期限</label><b>≥ {{ fmt(th?.min_years) }} 年</b></div>
          <div><label>信用评级</label><b>≥ {{ th?.min_rating || '—' }}</b></div>
          <div><label>目标只数</label><b>{{ th?.pool_size ?? '—' }} 只</b></div>
          <div><label>正股/强赎</label><b>{{ th?.exclude_st ? '剔ST、剔强赎' : '不剔除' }}</b></div>
        </div>
        <p class="micro">伪双低排查：自动剔除正股当期/扣非净利润 ≤0、连续两年年报 ROE&lt;0；财务数据缺失则放行并标记「待确认」。</p>
      </section>

      <div class="two-col">
        <section class="card">
          <h2>淘汰原因分布 <span class="micro">合计 {{ totalRejected }} 只</span></h2>
          <div v-if="rejectEntries.length" class="reject-list">
            <div v-for="[reason, count] in rejectEntries" :key="reason" class="reject-row">
              <span class="reason">{{ reason }}</span>
              <div class="track"><div class="fill" :style="{ width: `${Math.min(100, (count / Math.max(1, report.stats.total)) * 100)}%` }"></div></div>
              <b>{{ count }}</b>
            </div>
          </div>
          <p v-else class="empty">暂无淘汰记录</p>
        </section>

        <section class="card">
          <h2>组合建议 <span class="micro">{{ report.portfolio.method }}</span></h2>
          <p class="portfolio-sum">
            入选 <b>{{ report.portfolio.size }}</b> 只，每只 <b>{{ report.portfolio.weight_pct }}%</b>
          </p>
          <div class="tags">
            <span v-for="name in report.portfolio.names" :key="name || ''" class="tag">{{ name }}</span>
          </div>
          <p class="micro">分散配置、单一标的等权；双低值越低越靠前。仅为量化研究展示。</p>
        </section>
      </div>

      <section class="card">
        <div class="table-scroll">
          <table>
            <thead>
              <tr>
                <th class="num">#</th>
                <th>转债</th>
                <th>正股</th>
                <th class="num" title="转债最新价（元）">价格</th>
                <th class="num" title="转股溢价率（%）">溢价率</th>
                <th class="num" title="价格 + 转股溢价率，越低越便宜">双低值</th>
                <th class="num" title="纯债价值（元）">债底</th>
                <th>评级</th>
                <th class="num" title="剩余规模（亿元）">规模</th>
                <th class="num" title="剩余期限（年）">期限</th>
                <th class="num" title="到期收益率（%），估算值已标注">YTM</th>
                <th class="num">权重</th>
                <th title="正股归母净利润/扣非/年报ROE，自动剔除亏损的伪双低">正股基本面</th>
                <th>风险提示</th>
              </tr>
            </thead>
            <tbody>
              <tr v-for="it in report.items" :key="it.code">
                <td class="num rank">{{ it.rank }}</td>
                <td>
                  <span class="name">{{ it.name }}</span>
                  <span class="code">{{ it.code }}</span>
                </td>
                <td>
                  <span class="stock">{{ it.stock_name || '—' }}</span>
                  <span class="code">{{ it.stock_code || '' }}</span>
                </td>
                <td class="num">{{ fmt(it.price) }}</td>
                <td class="num">{{ fmtPct(it.premium_rt) }}</td>
                <td class="num">
                  <span class="dl" :class="dlTone(it.double_low)">{{ fmt(it.double_low) }}</span>
                </td>
                <td class="num">{{ fmt(it.pure_bond_value) }}</td>
                <td><span class="rating">{{ it.rating || '—' }}</span></td>
                <td class="num" :title="it.scale_source || ''">{{ fmtScale(it.scale_yi) }}</td>
                <td class="num">{{ fmtYears(it.years_left) }}</td>
                <td class="num" :title="it.ytm_estimated ? '按票息与到期赎回价估算' : '行情源直取'">
                  {{ fmtPct(it.ytm) }}<span v-if="it.ytm_estimated" class="est">*</span>
                </td>
                <td class="num">{{ fmt(it.weight_pct) }}%</td>
                <td>
                  <span class="q-chip" :class="qualityCell(it).tone" :title="qualityCell(it).tip">
                    {{ qualityCell(it).text }}
                  </span>
                </td>
                <td>
                  <span v-if="it.risk_flags.length" class="flags">
                    <span v-for="flag in it.risk_flags" :key="flag" class="flag">{{ flag }}</span>
                  </span>
                  <span v-else class="micro">—</span>
                </td>
              </tr>
            </tbody>
          </table>
        </div>
        <p v-if="!report.items.length" class="empty">
          当前阈值下无标的。市场整体溢价率处于高位时双低标的稀缺属正常现象，可切到宽松档观察。
        </p>
        <p class="micro">* YTM 为估算值：按逐年票息与到期赎回价折现反解，可能与实际成交收益率有差异。</p>
      </section>

      <section class="card">
        <h2>硬性卖出条件</h2>
        <ol class="sell-list">
          <li v-for="rule in report.sell_rules" :key="rule.rule">
            <b>{{ rule.rule }}</b><span>{{ rule.detail }}</span>
          </li>
        </ol>
        <p class="micro">{{ report.note }}</p>
        <p class="micro">数据来源：{{ report.source }}</p>
        <p class="disclaimer">
          <b>免责声明</b>：以上内容基于公开数据和量化分析，仅供参考，不构成投资建议。市场有风险，投资需谨慎。
          任何投资决策应结合个人风险承受能力、资金状况和投资目标独立判断，必要时咨询持牌专业机构。过往表现不预示未来收益。
        </p>
      </section>
    </template>
  </div>
</template>

<style scoped>
.cb-page { display: flex; flex-direction: column; gap: var(--space-lg); }
.page-head { display: flex; justify-content: space-between; align-items: flex-start; gap: var(--space-md); flex-wrap: wrap; }
h1 { font-size: 22px; margin-bottom: 4px; }
h2 { font-size: 15px; margin: 0 0 14px; }
.perspective { color: #d46b08; font-size: 13px; margin: 0 0 4px; }
.sub { color: var(--text-secondary); font-size: 12px; line-height: 1.6; margin: 0; max-width: 900px; }
.stale { color: #cf1322; margin-left: 8px; }
.fund-excluded { color: #cf1322; margin-left: 8px; }
.head-actions { display: flex; gap: var(--space-sm); align-items: center; }
.btn-secondary { padding: 7px 14px; cursor: pointer; }

.profile-bar { display: flex; gap: 10px; flex-wrap: wrap; }
.profile-btn {
  display: flex; flex-direction: column; align-items: flex-start; gap: 3px;
  padding: 10px 16px; min-width: 210px; cursor: pointer;
  border: 1px solid var(--border-color, #d9d9d9); border-radius: 8px;
  background: var(--bg-light); color: var(--text-primary);
}
.profile-btn strong { font-size: 14px; }
.profile-btn small { font-size: 11px; color: var(--text-secondary); }
.profile-btn.active { border-color: #d46b08; background: #fff7e6; }
.profile-btn.active strong { color: #d46b08; }
.profile-btn:disabled { opacity: .6; cursor: not-allowed; }

.notice { padding: 10px 14px; border-radius: 6px; background: #e6f4ff; color: #0958d9; font-size: 13px; }
.notice.error { background: #fff1f0; color: #cf1322; }
.card { padding: 18px; border: 1px solid var(--border-color, #e8e8e8); border-radius: 10px; background: var(--bg-light); }
.badge { font-size: 11px; font-weight: 400; padding: 2px 8px; border-radius: 10px; margin-left: 8px; }
.badge.ok { background: #f6ffed; color: #389e0d; }
.badge.muted { background: #f5f5f5; color: #8c8c8c; }
.th-grid { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 12px; }
.th-grid > div { display: flex; flex-direction: column; gap: 4px; padding: 10px 12px; background: var(--bg-hover, #fafafa); border-radius: 6px; }
.th-grid label { font-size: 11px; color: var(--text-secondary); }
.th-grid b { font-size: 15px; }

.two-col { display: grid; grid-template-columns: 1fr 1fr; gap: var(--space-lg); }
.reject-list { display: flex; flex-direction: column; gap: 8px; }
.reject-row { display: grid; grid-template-columns: 110px 1fr 36px; align-items: center; gap: 8px; font-size: 12px; }
.reason { color: var(--text-secondary); }
.track { height: 7px; background: #f0f0f0; border-radius: 4px; overflow: hidden; }
.fill { height: 100%; background: #fa8c16; }
.reject-row b { text-align: right; }
.portfolio-sum { font-size: 13px; margin: 0 0 10px; }
.tags { display: flex; flex-wrap: wrap; gap: 6px; }
.tag { padding: 3px 9px; background: #fff7e6; color: #d46b08; border-radius: 12px; font-size: 12px; }

.table-scroll { overflow-x: auto; }
table { width: 100%; border-collapse: collapse; font-size: 12px; }
th, td { padding: 9px 8px; border-bottom: 1px solid var(--border-color, #f0f0f0); text-align: left; white-space: nowrap; }
th { color: var(--text-secondary); font-weight: 500; background: var(--bg-hover, #fafafa); }
.num { text-align: right; }
.rank { color: var(--text-secondary); }
.name { font-weight: 600; }
.code, .stock { display: block; font-size: 11px; color: var(--text-secondary); }
.dl { font-weight: 700; }
.dl.excellent { color: #389e0d; }
.dl.acceptable { color: #d46b08; }
.rating { padding: 2px 7px; background: #f0f5ff; color: #1d39c4; border-radius: 4px; font-size: 11px; }
.est { color: #fa8c16; }
.flags { display: inline-flex; gap: 4px; flex-wrap: wrap; }
.flag { padding: 2px 6px; background: #fff1f0; color: #cf1322; border-radius: 4px; font-size: 11px; }
.q-chip { padding: 2px 6px; border-radius: 4px; font-size: 11px; white-space: nowrap; }
.q-chip.ok { background: #f6ffed; color: #389e0d; }
.q-chip.warn { background: #fffbe6; color: #ad6800; }
.q-chip.na { color: var(--text-secondary); }
.empty { padding: 20px; text-align: center; color: var(--text-secondary); font-size: 13px; }
.micro { font-size: 11px; color: var(--text-secondary); margin: 10px 0 0; }

.sell-list { margin: 0; padding-left: 20px; font-size: 13px; line-height: 1.9; }
.sell-list b { margin-right: 10px; }
.disclaimer { margin-top: 14px; padding: 10px 12px; background: var(--bg-hover, #fafafa); border-radius: 6px; font-size: 11px; color: var(--text-secondary); line-height: 1.7; }

@media (max-width: 1100px) { .two-col { grid-template-columns: 1fr; } }
@media (max-width: 760px) {
  .th-grid { grid-template-columns: repeat(2, 1fr); }
  .profile-btn { min-width: 100%; }
}
</style>
