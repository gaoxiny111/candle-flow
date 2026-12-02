<script setup lang="ts">
/**
 * 美林投资时钟（PMI × CPI 四象限）——首页宏观面板。
 *
 * 坐标轴口径（必须与后端判定同源，前端不得另写一套）：
 *   横轴 = 增长动能 = PMI − 50（>0 扩张）
 *   纵轴 = 通胀动能 = CPI 同比近3月均值 − 前3月均值（>0 上行）
 * 两轴都以 0 为分界，所以「点落在哪个象限」与卡片上的判定永远一致；
 * 若改用 CPI 绝对值画纵轴，再做一条"中枢线"，就会出现图在一侧、标签在另一侧。
 *
 * 自绘 SVG（无图表库）：只有 4 块底色 + 1 条轨迹 + 若干刻度，引入
 * lightweight-charts / echarts 反而要 hack 象限配色，还会把 bundle 顶上去。
 */
import { computed, onMounted, onUnmounted, ref } from 'vue'
import { fetchMacroClock, type MacroClockPoint, type MacroClockResult } from '@/api'

const clock = ref<MacroClockResult | null>(null)
const loading = ref(false)
const loadErr = ref('')

const QCOLOR: Record<string, string> = {
  recovery: '#52c41a',
  overheating: '#f5222d',
  stagflation: '#faad14',
  recession: '#1677ff',
}
/** 象限在画布上的方位：直接由后端增长/通胀方向推导，避免前后端各写一套映射。
 *  x>0（增长扩张）在右，通胀>0 在上：
 *  左上 = 复苏，右上 = 过热，左下 = 衰退，右下 = 滞胀。
 */
function quadrantPos(q: MacroClockResult['quadrants'][number]): 'tr' | 'tl' | 'br' | 'bl' {
  return `${q.inflation === 'up' ? 't' : 'b'}${q.growth === 'up' ? 'r' : 'l'}` as 'tr' | 'tl' | 'br' | 'bl'
}

async function load(force = false) {
  loading.value = true
  loadErr.value = ''
  try {
    const res = await fetchMacroClock(force)
    clock.value = res.data
    if (!res.data.available) loadErr.value = res.data.error || '数据源暂不可用'
  } catch (e: any) {
    loadErr.value = e?.message || '投资时钟加载失败'
  } finally {
    loading.value = false
  }
}

onMounted(() => load())

// ------------------------------------------------------------------ 画布几何

const PAD = { l: 58, r: 18, t: 22, b: 46 }
const HEIGHT = 372

const wrapRef = ref<HTMLDivElement | null>(null)
const width = ref(620)
let ro: ResizeObserver | null = null

onMounted(() => {
  if (!wrapRef.value) return
  width.value = wrapRef.value.clientWidth || 620
  ro = new ResizeObserver((entries) => {
    const w = entries[0]?.contentRect.width
    if (w && Math.abs(w - width.value) > 1) width.value = w
  })
  ro.observe(wrapRef.value)
})

onUnmounted(() => {
  ro?.disconnect()
  ro = null
})

const innerW = computed(() => Math.max(180, width.value - PAD.l - PAD.r))
const innerH = computed(() => Math.max(140, HEIGHT - PAD.t - PAD.b))

const points = computed<MacroClockPoint[]>(() => clock.value?.history || [])

/** 轴半宽取「数据的 1.1 倍」并向上取整到刻度步长，保证 0 永远在正中。 */
function axisHalf(maxAbs: number, step: number) {
  const target = Math.max(maxAbs * 1.1, step * 2)
  const half = Math.ceil(target / step) * step
  return Math.round(half * 1000) / 1000
}

const xHalf = computed(() => {
  const m = Math.max(0, ...points.value.map((p) => Math.abs(p.growth)))
  return axisHalf(m, 0.3)
})
const yHalf = computed(() => {
  const m = Math.max(0, ...points.value.map((p) => Math.abs(p.inflation)))
  return axisHalf(m, 0.1)
})

const xAt = (v: number) => PAD.l + ((v + xHalf.value) / (2 * xHalf.value)) * innerW.value
const yAt = (v: number) => PAD.t + ((yHalf.value - v) / (2 * yHalf.value)) * innerH.value

const cx = computed(() => xAt(0))
const cy = computed(() => yAt(0))

function ticks(half: number) {
  return [-half, -half / 2, 0, half / 2, half]
}

const xTicks = computed(() => ticks(xHalf.value))
const yTicks = computed(() => ticks(yHalf.value))

const fmtSigned = (v: number | null | undefined, digits = 2) =>
  v == null || !Number.isFinite(v) ? '—' : `${v > 0 ? '+' : ''}${v.toFixed(digits)}`

/** 四象限底色块：以 0 轴为界，铺满对应方位。 */
const quads = computed(() =>
  (clock.value?.quadrants || []).map((q) => {
    const pos = quadrantPos(q)
    const x1 = pos === 'tr' || pos === 'br' ? cx.value : PAD.l
    const x2 = pos === 'tr' || pos === 'br' ? PAD.l + innerW.value : cx.value
    const y1 = pos === 'tl' || pos === 'tr' ? PAD.t : cy.value
    const y2 = pos === 'tl' || pos === 'tr' ? cy.value : PAD.t + innerH.value
    const isCur = Boolean(q.is_current)
    return {
      key: q.key,
      name: q.name,
      assets: q.assets.join(' / '),
      color: QCOLOR[q.key] || '#8c8c8c',
      pos,
      x: Math.min(x1, x2),
      y: Math.min(y1, y2),
      w: Math.max(1, Math.abs(x2 - x1)),
      h: Math.max(1, Math.abs(y2 - y1)),
      isCur,
    }
  }),
)

const pathD = computed(() => {
  if (!points.value.length) return ''
  return points.value
    .map((p, i) => `${i === 0 ? 'M' : 'L'}${xAt(p.growth).toFixed(1)},${yAt(p.inflation).toFixed(1)}`)
    .join(' ')
})

const dots = computed(() =>
  points.value.map((p, i) => ({
    ...p,
    x: xAt(p.growth),
    y: yAt(p.inflation),
    color: QCOLOR[p.quadrant] || '#8c8c8c',
    last: i === points.value.length - 1,
  })),
)

const lastDot = computed(() => dots.value[dots.value.length - 1] || null)

/** 最新点标签：优先放点的右侧（不压住来时的轨迹），贴边则翻到左侧。 */
const lastLabel = computed(() => {
  const d = lastDot.value
  if (!d) return null
  const w = 132
  const h = 34
  const right = d.x + 12
  const fitsRight = right + w <= PAD.l + innerW.value - 2
  const x = fitsRight ? right : Math.max(PAD.l + 2, d.x - w - 12)
  const y = Math.min(Math.max(d.y - h / 2, PAD.t + 2), PAD.t + innerH.value - h - 2)
  return { x, y, w, h, side: fitsRight ? 'right' : 'left' }
})

const asOf = computed(() => clock.value?.as_of || '—')
const pmi = computed(() => clock.value?.pmi || null)
const cpi = computed(() => clock.value?.cpi || null)
const quad = computed(() => clock.value?.quadrant || null)

const trail = computed(() =>
  points.value.map((p) => ({
    month: p.month,
    color: QCOLOR[p.quadrant] || '#8c8c8c',
    title: `${p.month} · PMI ${p.pmi} · CPI ${p.cpi}% · 增长${p.growth_direction === 'up' ? '↑' : '↓'} 通胀${p.inflation_direction === 'up' ? '↑' : '↓'}`,
  })),
)
</script>

<template>
  <section class="card mc-card">
    <div class="mc-head">
      <h2>美林投资时钟 <span class="hint">PMI × CPI 四象限 · 大类资产轮动</span></h2>
      <div class="mc-head-right">
        <span v-if="clock?.stale" class="micro warn">数据源暂不可用，显示上次成功结果</span>
        <span class="micro">数据月份 {{ asOf }}</span>
        <button class="link-btn" :disabled="loading" @click="load(true)">
          {{ loading ? '加载中…' : '刷新指标' }}
        </button>
      </div>
    </div>

    <p v-if="!clock && loading" class="hint">宏观指标加载中…</p>
    <p v-else-if="loadErr && !clock?.available" class="hint">{{ loadErr }}，稍后刷新重试。</p>

    <div v-else-if="clock?.available" class="mc-body">
      <div class="mc-main">
        <!-- 四象限散点图 -->
        <div class="mc-chart" ref="wrapRef">
          <svg :width="width" :height="HEIGHT" role="img" aria-label="美林投资时钟四象限">
            <g>
              <rect
                v-for="q in quads"
                :key="q.key"
                :x="q.x"
                :y="q.y"
                :width="q.w"
                :height="q.h"
                :fill="q.color"
                :fill-opacity="q.isCur ? 0.2 : 0.07"
                :stroke="q.isCur ? q.color : 'none'"
                :stroke-opacity="q.isCur ? 0.55 : 0"
                stroke-width="1.5"
              />
            </g>

            <!-- 象限名（贴各自外角，避开中心轨迹） -->
            <g class="mc-quad-label">
              <template v-for="q in quads" :key="`lb-${q.key}`">
                <text
                  v-if="q.pos === 'tr'"
                  :x="PAD.l + innerW - 12"
                  :y="PAD.t + 22"
                  text-anchor="end"
                  :fill="q.color"
                  :opacity="q.isCur ? 1 : 0.78"
                >
                  {{ q.name }}{{ q.isCur ? ' · 当前' : '' }}
                  <tspan :x="PAD.l + innerW - 12" dy="15" class="sub">{{ q.assets }}</tspan>
                </text>
                <text
                  v-else-if="q.pos === 'tl'"
                  :x="PAD.l + 12"
                  :y="PAD.t + 22"
                  :fill="q.color"
                  :opacity="q.isCur ? 1 : 0.78"
                >
                  {{ q.name }}{{ q.isCur ? ' · 当前' : '' }}
                  <tspan :x="PAD.l + 12" dy="15" class="sub">{{ q.assets }}</tspan>
                </text>
                <text
                  v-else-if="q.pos === 'bl'"
                  :x="PAD.l + 12"
                  :y="PAD.t + innerH - 24"
                  :fill="q.color"
                  :opacity="q.isCur ? 1 : 0.78"
                >
                  {{ q.name }}{{ q.isCur ? ' · 当前' : '' }}
                  <tspan :x="PAD.l + 12" dy="15" class="sub">{{ q.assets }}</tspan>
                </text>
                <text
                  v-else
                  :x="PAD.l + innerW - 12"
                  :y="PAD.t + innerH - 24"
                  text-anchor="end"
                  :fill="q.color"
                  :opacity="q.isCur ? 1 : 0.78"
                >
                  {{ q.name }}{{ q.isCur ? ' · 当前' : '' }}
                  <tspan :x="PAD.l + innerW - 12" dy="15" class="sub">{{ q.assets }}</tspan>
                </text>
              </template>
            </g>

            <!-- 零轴：PMI 50 荣枯线 / CPI 动能 0 -->
            <line :x1="cx" :y1="PAD.t" :x2="cx" :y2="PAD.t + innerH" class="mc-zero" />
            <line :x1="PAD.l" :y1="cy" :x2="PAD.l + innerW" :y2="cy" class="mc-zero" />

            <!-- 刻度 -->
            <g class="mc-axis">
              <g v-for="t in xTicks" :key="`xt-${t}`">
                <line :x1="xAt(t)" :y1="PAD.t + innerH" :x2="xAt(t)" :y2="PAD.t + innerH + 4" />
                <text :x="xAt(t)" :y="PAD.t + innerH + 17" text-anchor="middle">
                  {{ t === 0 ? '50' : fmtSigned(t, 1) }}
                </text>
              </g>
              <g v-for="t in yTicks" :key="`yt-${t}`">
                <line :x1="PAD.l - 4" :y1="yAt(t)" :x2="PAD.l" :y2="yAt(t)" />
                <text :x="PAD.l - 8" :y="yAt(t)" text-anchor="end" dominant-baseline="middle">
                  {{ t === 0 ? '0' : fmtSigned(t, 2) }}
                </text>
              </g>
            </g>

            <!-- 轴标题 -->
            <text :x="PAD.l + innerW / 2" :y="HEIGHT - 8" text-anchor="middle" class="mc-axis-title">
              增长动能（PMI − 50）→ 扩张
            </text>
            <text
              :x="14"
              :y="PAD.t + innerH / 2"
              text-anchor="middle"
              class="mc-axis-title"
              :transform="`rotate(-90 14 ${PAD.t + innerH / 2})`"
            >
              通胀动能（CPI 近3月均值环比, pp）→ 上行
            </text>

            <!-- 近 12 月轨迹 -->
            <path :d="pathD" class="mc-path" />
            <g v-for="d in dots" :key="`dot-${d.month}`">
              <circle
                :cx="d.x"
                :cy="d.y"
                :r="d.last ? 6 : 3.4"
                :fill="d.last ? d.color : 'var(--bg-light, #fff)'"
                :stroke="d.color"
                :stroke-width="d.last ? 2 : 1.6"
              >
                <title>{{ d.month }}：PMI {{ d.pmi }} · CPI {{ d.cpi }}% · 动能 {{ fmtSigned(d.inflation, 2) }}pp</title>
              </circle>
            </g>

            <!-- 最新点标签 -->
            <g v-if="lastDot && lastLabel">
              <rect
                :x="lastLabel.x"
                :y="lastLabel.y"
                :width="lastLabel.w"
                :height="lastLabel.h"
                rx="6"
                class="mc-tip-bg"
              />
              <text :x="lastLabel.x + 8" :y="lastLabel.y + 14" class="mc-tip-t">
                {{ lastDot.month }} · PMI {{ lastDot.pmi }}
              </text>
              <text :x="lastLabel.x + 8" :y="lastLabel.y + 27" class="mc-tip-sub">
                CPI {{ lastDot.cpi }}% · 动能 {{ fmtSigned(lastDot.inflation, 2) }}pp
              </text>
            </g>
          </svg>

          <div class="mc-trail">
            <span class="micro">近 {{ trail.length }} 月轨迹</span>
            <div class="trail-cells">
              <span
                v-for="t in trail"
                :key="`tr-${t.month}`"
                class="trail-cell"
                :style="{ background: t.color }"
                :title="t.title"
              />
            </div>
            <span class="micro">{{ trail[0]?.month }} → {{ trail[trail.length - 1]?.month }}</span>
          </div>
        </div>

        <!-- 当期读数 -->
        <div class="mc-side">
          <div class="mc-now" :class="`tone-${quad?.tone || 'muted'}`">
            <div class="micro">当前象限 · {{ asOf }}</div>
            <div class="mc-name">{{ quad?.name }}</div>
            <div class="mc-action">{{ quad?.action }}</div>
            <div class="micro">{{ quad?.condition }}</div>
            <div class="mc-assets">最优资产：{{ quad?.assets.join(' / ') }}</div>
          </div>

          <div v-if="pmi" class="mc-metric">
            <div class="micro">官方制造业 PMI · {{ pmi.period }}</div>
            <div class="mc-value" :class="pmi.direction === 'up' ? 'up' : 'down'">
              {{ pmi.value.toFixed(1) }}
              <span class="mc-badge" :class="pmi.direction">{{ pmi.state }}</span>
            </div>
            <div class="micro">
              前值 {{ pmi.prev == null ? '—' : pmi.prev.toFixed(1) }} ·
              环比 {{ fmtSigned(pmi.delta, 1) }} · 近3月均值 {{ pmi.ma3 == null ? '—' : pmi.ma3.toFixed(1) }}
            </div>
            <div class="micro">{{ pmi.line.toFixed(0) }} 为荣枯线，≥{{ pmi.line.toFixed(0) }} 记扩张</div>
          </div>

          <div v-if="cpi" class="mc-metric">
            <div class="micro">CPI 同比 · {{ cpi.period }}</div>
            <div class="mc-value" :class="cpi.direction === 'up' ? 'up' : 'down'">
              {{ cpi.yoy.toFixed(1) }}%
              <span class="mc-badge" :class="cpi.direction">{{ cpi.state }}</span>
            </div>
            <div class="micro">
              前值 {{ cpi.prev == null ? '—' : cpi.prev.toFixed(1) + '%' }} ·
              环比 {{ fmtSigned(cpi.delta, 1) }}pp ·
              近3月均值 {{ cpi.ma3 == null ? '—' : cpi.ma3.toFixed(2) + '%' }}
            </div>
            <div class="micro">
              通胀动能 {{ fmtSigned(cpi.momentum, 2) }}pp
              （近{{ cpi.window }}月均值 {{ cpi.ma3 == null ? '—' : cpi.ma3.toFixed(2) }}
              − 前{{ cpi.window }}月 {{ cpi.ma3_prev == null ? '—' : cpi.ma3_prev.toFixed(2) }}）
            </div>
          </div>
        </div>
      </div>

      <!-- 极简判断矩阵 -->
      <div class="mc-matrix">
        <div
          v-for="q in clock.quadrants"
          :key="`mx-${q.key}`"
          class="mx-cell"
          :class="[`tone-${q.tone}`, { 'is-current': q.is_current }]"
        >
          <div class="mx-top">
            <span class="mx-name">{{ q.name }}</span>
            <span class="mx-asset">{{ q.assets.join(' / ') }}</span>
          </div>
          <div class="micro">{{ q.condition }}</div>
          <div class="mx-detail">{{ q.detail }}</div>
        </div>
      </div>

      <p class="micro mc-note">{{ clock.note }}</p>
    </div>
  </section>
</template>

<style scoped>
.mc-card { display: block; }
h2 { font-size: 16px; margin: 0; }
.hint, .micro { color: var(--text-secondary); font-size: 13px; }
.micro { line-height: 1.6; }
.micro.warn { color: #faad14; }
.mc-head { display: flex; justify-content: space-between; align-items: center; gap: var(--space-md); flex-wrap: wrap; }
.mc-head-right { display: flex; align-items: center; gap: 12px; flex-wrap: wrap; }
.link-btn { background: transparent; color: var(--color-primary); padding: 2px 6px; font-size: 13px; }
.mc-body { display: flex; flex-direction: column; gap: 14px; margin-top: var(--space-md); }
.mc-main { display: grid; grid-template-columns: minmax(0, 1.35fr) minmax(240px, 1fr); gap: 16px; }
.mc-chart { min-width: 0; }
.mc-chart svg { display: block; width: 100%; height: auto; }
.mc-zero { stroke: var(--text-secondary); stroke-opacity: 0.45; stroke-dasharray: 4 4; stroke-width: 1; }
.mc-axis text { fill: var(--text-secondary); font-size: 11px; }
.mc-axis line { stroke: var(--text-secondary); stroke-opacity: 0.45; }
.mc-axis-title { fill: var(--text-secondary); font-size: 11px; }
.mc-quad-label text { font-size: 13px; font-weight: 700; }
.mc-quad-label .sub { font-size: 11px; font-weight: 500; opacity: 0.9; }
.mc-path { fill: none; stroke: var(--text-secondary); stroke-opacity: 0.55; stroke-width: 1.6; stroke-linejoin: round; }
.mc-tip-bg { fill: var(--bg-light, #fff); stroke: var(--border-color); stroke-width: 1; opacity: 0.97; }
.mc-tip-t { fill: var(--text-primary); font-size: 11px; font-weight: 600; }
.mc-tip-sub { fill: var(--text-secondary); font-size: 10.5px; }
.mc-trail { display: flex; align-items: center; gap: 8px; flex-wrap: wrap; margin-top: 4px; }
.trail-cells { display: flex; gap: 3px; }
.trail-cell { width: 14px; height: 8px; border-radius: 2px; opacity: 0.85; }
.mc-side { display: flex; flex-direction: column; gap: 10px; }
.mc-now { padding: 12px 14px; border-radius: 8px; border: 1px solid var(--border-color); }
.mc-name { font-size: 22px; font-weight: 700; line-height: 1.3; margin: 2px 0; }
.mc-action { font-size: 14px; font-weight: 600; margin-bottom: 4px; }
.mc-assets { font-size: 13px; font-weight: 600; margin-top: 6px; }
.mc-metric { padding: 10px 14px; border-radius: 8px; border: 1px solid var(--border-color); background: rgba(127, 127, 127, 0.04); }
.mc-value { font-size: 24px; font-weight: 650; line-height: 1.3; margin: 2px 0 4px; display: flex; align-items: center; gap: 8px; }
.mc-value.up { color: var(--color-up); }
.mc-value.down { color: var(--color-down); }
.mc-badge { font-size: 12px; font-weight: 600; padding: 1px 8px; border-radius: 4px; background: rgba(127, 127, 127, 0.12); color: var(--text-secondary); }
.mc-badge.up { background: rgba(245, 34, 45, 0.12); color: #cf1322; }
.mc-badge.down { background: rgba(82, 196, 26, 0.15); color: #389e0d; }
.mc-matrix { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 8px; }
.mx-cell { padding: 10px 12px; border: 1px solid var(--border-color); border-radius: 8px; opacity: 0.76; }
.mx-cell.is-current { opacity: 1; outline: 2px solid currentColor; outline-offset: -2px; }
.mx-top { display: flex; justify-content: space-between; align-items: baseline; gap: 6px; }
.mx-name { font-size: 14px; font-weight: 700; }
.mx-asset { font-size: 12px; font-weight: 600; }
.mx-detail { font-size: 12px; line-height: 1.55; margin-top: 4px; opacity: 0.92; }
.mc-note { margin: 0; }
.tone-hot { background: #fff2f0; border-color: #ffccc7; color: #a8071a; }
.tone-warn { background: #fffbe6; border-color: #ffe58f; color: #ad4e00; }
.tone-calm { background: #e6f4ff; border-color: #91caff; color: #0958d9; }
.tone-cold { background: #f6ffed; border-color: #b7eb8f; color: #237804; }
.tone-muted { background: rgba(127, 127, 127, 0.06); }
/* 深色主题：浅底深字会变成刺眼白块，改为低透明度色染 + 亮字 */
[data-theme='dark'] .tone-hot { background: rgba(245, 34, 45, 0.14); border-color: rgba(245, 34, 45, 0.45); color: #ffa39e; }
[data-theme='dark'] .tone-warn { background: rgba(250, 173, 20, 0.14); border-color: rgba(250, 173, 20, 0.42); color: #ffd666; }
[data-theme='dark'] .tone-calm { background: rgba(22, 119, 255, 0.16); border-color: rgba(22, 119, 255, 0.45); color: #91caff; }
[data-theme='dark'] .tone-cold { background: rgba(82, 196, 26, 0.14); border-color: rgba(82, 196, 26, 0.42); color: #95de64; }
[data-theme='dark'] .tone-muted { background: rgba(255, 255, 255, 0.05); }
[data-theme='dark'] .mc-badge.up { background: rgba(245, 34, 45, 0.2); color: #ffa39e; }
[data-theme='dark'] .mc-badge.down { background: rgba(82, 196, 26, 0.2); color: #95de64; }
@media (max-width: 1000px) {
  .mc-main { grid-template-columns: 1fr; }
  .mc-matrix { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
@media (max-width: 620px) {
  .mc-matrix { grid-template-columns: 1fr; }
}
</style>
