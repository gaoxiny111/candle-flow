<script setup lang="ts">
/**
 * 宏观估值走势图（自绘 SVG，无第三方图表依赖）。
 *
 * 为什么不用 lightweight-charts：本项目只在 K 线场景引入它，横向分带（估值温度带）
 * 与右侧阈值标签需要大量 hack；而这里只有一条折线 + 色带 + 虚线，自绘反而更可控、
 * 也不增加 bundle。图上的分带与虚线**必须**和后端判定阈值同源（bands/refLines 由接口下发），
 * 不允许前端另写一套阈值，否则会出现"图上说便宜、卡片说贵"。
 */
import { computed, onMounted, onUnmounted, ref } from 'vue'

export interface TrendBand {
  from: number | null
  to: number | null
  label: string
  color: string
  line: string
}

export interface TrendRefLine {
  value: number
  label: string
  color?: string
}

export type TrendPoint = [string, number]

const props = withDefaults(
  defineProps<{
    points: TrendPoint[]
    bands: TrendBand[]
    refLines?: TrendRefLine[]
    ranges?: { key: string; label: string }[]
    range?: string
    unit?: string
    color?: string
    height?: number
    loading?: boolean
  }>(),
  {
    refLines: () => [],
    ranges: () => [],
    range: '',
    unit: '',
    color: '#1677ff',
    height: 220,
    loading: false,
  },
)

const emit = defineEmits<{ 'update:range': [key: string] }>()

const PAD = { l: 48, r: 62, t: 16, b: 26 }

const wrapRef = ref<HTMLDivElement | null>(null)
const width = ref(680)
const hoverIdx = ref<number | null>(null)

let ro: ResizeObserver | null = null

onMounted(() => {
  if (!wrapRef.value) return
  width.value = wrapRef.value.clientWidth || 680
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

const innerW = computed(() => Math.max(140, width.value - PAD.l - PAD.r))
const innerH = computed(() => Math.max(80, props.height - PAD.t - PAD.b))

const times = computed(() => props.points.map((p) => Date.parse(`${p[0]}T00:00:00Z`)))

/** 让刻度落在 1/2/2.5/5 × 10^n 上，避免出现 126.4、103.2 这种读数。 */
function niceStep(span: number, count: number): number {
  const raw = span / Math.max(1, count)
  if (!Number.isFinite(raw) || raw <= 0) return 1
  const mag = 10 ** Math.floor(Math.log10(raw))
  const norm = raw / mag
  const mult = norm <= 1 ? 1 : norm <= 2 ? 2 : norm <= 2.5 ? 2.5 : norm <= 5 ? 5 : 10
  return mult * mag
}

const domain = computed(() => {
  const vals = props.points.map((p) => p[1]).filter((v) => Number.isFinite(v))
  if (!vals.length) return { lo: 0, hi: 1 }
  let lo = Math.min(...vals)
  let hi = Math.max(...vals)
  const span0 = hi - lo || Math.abs(hi) || 1
  // 阈值线只有在「离数据不远」时才拉进视野：巴菲特指标 62% 与 120% 线相距一倍，
  // 硬把 120 拉进来会把曲线压成一条贴在底部的细线，反而看不清走势。
  for (const r of props.refLines) {
    if (!Number.isFinite(r.value)) continue
    if (r.value >= lo - span0 * 0.5 && r.value <= hi + span0 * 0.5) {
      lo = Math.min(lo, r.value)
      hi = Math.max(hi, r.value)
    }
  }
  if (hi - lo < 1e-9) {
    lo -= 1
    hi += 1
  }
  const step = niceStep(hi - lo, 4)
  const pad = (hi - lo) * 0.06
  const snappedLo = Math.floor((lo - pad) / step) * step
  const snappedHi = Math.ceil((hi + pad) / step) * step
  return { lo: snappedLo, hi: snappedHi }
})

const tickStep = computed(() => niceStep(domain.value.hi - domain.value.lo, 4))

const tickDigits = computed(() => {
  const s = tickStep.value
  if (s >= 1) return 0
  if (s >= 0.1) return 1
  return 2
})

function xAt(i: number): number {
  const ts = times.value
  if (!ts.length) return PAD.l
  const t0 = ts[0]
  const t1 = ts[ts.length - 1]
  if (t1 <= t0) return PAD.l + innerW.value / 2
  return PAD.l + ((ts[i] - t0) / (t1 - t0)) * innerW.value
}

function yAt(v: number): number {
  const { lo, hi } = domain.value
  const ratio = (v - lo) / (hi - lo)
  return PAD.t + (1 - Math.min(1, Math.max(0, ratio))) * innerH.value
}

const pathD = computed(() => {
  if (props.points.length < 2) return ''
  return props.points
    .map((p, i) => `${i === 0 ? 'M' : 'L'}${xAt(i).toFixed(1)},${yAt(p[1]).toFixed(1)}`)
    .join(' ')
})

const areaD = computed(() => {
  if (!pathD.value) return ''
  const bottom = (PAD.t + innerH.value).toFixed(1)
  return `${pathD.value} L${xAt(props.points.length - 1).toFixed(1)},${bottom} L${PAD.l.toFixed(1)},${bottom} Z`
})

/** 分带矩形：null 端点用坐标域边界代替，保证色带铺满整个绘图区。
 *  用饱和的 line 色 + 低透明度填充，而不是后端给的浅色底：
 *  浅色底在暗色主题下会变成刺眼亮块，低透明度对两套主题都成立。 */
const bandRects = computed(() =>
  props.bands
    .map((b) => {
      const top = b.to == null ? domain.value.hi : b.to
      const bottom = b.from == null ? domain.value.lo : b.from
      const y1 = yAt(top)
      const y2 = yAt(bottom)
      return {
        key: `${b.label}-${b.from}-${b.to}`,
        y: Math.min(y1, y2),
        h: Math.max(1, Math.abs(y2 - y1)),
        color: b.line,
      }
    })
    .filter((r) => r.h > 0.5),
)

const yTicks = computed(() => {
  const { lo, hi } = domain.value
  const step = tickStep.value
  const out: number[] = []
  const start = Math.ceil(lo / step - 1e-9) * step
  for (let v = start; v <= hi + step * 1e-9; v += step) {
    out.push(Number((Math.round(v / step) * step).toFixed(6)))
  }
  return out
})

const xTicks = computed(() => {
  const n = props.points.length
  if (!n) return []
  const count = Math.min(5, n)
  const out: { x: number; label: string }[] = []
  for (let i = 0; i < count; i++) {
    const idx = Math.round((i * (n - 1)) / Math.max(1, count - 1))
    const d = props.points[idx][0]
    out.push({ x: xAt(idx), label: d.slice(2).replace(/-/g, '/') })
  }
  return out
})

const refLines = computed(() =>
  props.refLines
    .filter((r) => Number.isFinite(r.value))
    // 用**值域**判断是否可见，不能用 clamp 后的坐标：yAt 会把域外值压到边框，
    // 于是 120% 会画在刻度 100 的位置却标着"高估 120%"，属于会误导的错标。
    .filter((r) => r.value >= domain.value.lo && r.value <= domain.value.hi)
    .map((r) => ({ ...r, y: yAt(r.value) })),
)

const lastPoint = computed(() => {
  const n = props.points.length
  if (!n) return null
  const [d, v] = props.points[n - 1]
  return { x: xAt(n - 1), y: yAt(v), v, d }
})

const fmt = (v: number) => (props.unit === '%' ? `${v.toFixed(1)}%` : v.toFixed(2))

const hover = computed(() => {
  const i = hoverIdx.value
  if (i == null || !props.points[i]) return null
  const [d, v] = props.points[i]
  return { x: xAt(i), y: yAt(v), v, d }
})

const tipStyle = computed(() => {
  const h = hover.value
  if (!h) return {}
  const left = Math.min(Math.max(h.x + 12, 4), Math.max(4, width.value - 132))
  const top = Math.min(Math.max(h.y - 46, 4), Math.max(4, props.height - 52))
  return { left: `${left}px`, top: `${top}px` }
})

function onMove(ev: MouseEvent) {
  const n = props.points.length
  if (!n) return
  const rect = (ev.currentTarget as HTMLElement).getBoundingClientRect()
  const x = ev.clientX - rect.left
  // 二分找最近的采样点
  let lo = 0
  let hi = n - 1
  while (lo < hi) {
    const mid = (lo + hi) >> 1
    if (xAt(mid) < x) lo = mid + 1
    else hi = mid
  }
  const prev = Math.max(0, lo - 1)
  hoverIdx.value = Math.abs(xAt(lo) - x) <= Math.abs(xAt(prev) - x) ? lo : prev
}

function onLeave() {
  hoverIdx.value = null
}
</script>

<template>
  <div class="trend-chart">
    <div v-if="ranges.length" class="tc-ranges">
      <button
        v-for="r in ranges"
        :key="r.key"
        class="tc-range"
        :class="{ active: r.key === range }"
        :disabled="loading"
        @click="emit('update:range', r.key)"
      >
        {{ r.label }}
      </button>
    </div>

    <div ref="wrapRef" class="tc-canvas" :style="{ height: `${height}px` }">
      <svg :width="width" :height="height" @mousemove="onMove" @mouseleave="onLeave">
        <!-- 估值分带 -->
        <rect
          v-for="b in bandRects"
          :key="b.key"
          class="tc-band"
          :x="PAD.l"
          :y="b.y"
          :width="innerW"
          :height="b.h"
          :fill="b.color"
        />

        <!-- 横向网格 + y 轴刻度 -->
        <g class="tc-axis">
          <template v-for="(t, i) in yTicks" :key="`y${i}`">
            <line :x1="PAD.l" :x2="PAD.l + innerW" :y1="yAt(t)" :y2="yAt(t)" />
            <text :x="PAD.l - 8" :y="yAt(t)" text-anchor="end" dominant-baseline="middle">
              {{ t.toFixed(tickDigits) }}
            </text>
          </template>
          <text
            v-for="(t, i) in xTicks"
            :key="`x${i}`"
            :x="t.x"
            :y="height - 8"
            text-anchor="middle"
          >
            {{ t.label }}
          </text>
        </g>

        <!-- 面积 + 折线 -->
        <path v-if="areaD" :d="areaD" :fill="color" fill-opacity="0.08" />
        <path
          v-if="pathD"
          :d="pathD"
          fill="none"
          :stroke="color"
          stroke-width="1.8"
          stroke-linejoin="round"
          stroke-linecap="round"
        />

        <!-- 阈值虚线（右侧标注） -->
        <g v-for="(r, i) in refLines" :key="`r${i}`">
          <line
            :x1="PAD.l"
            :x2="PAD.l + innerW"
            :y1="r.y"
            :y2="r.y"
            :stroke="r.color || '#8c8c8c'"
            stroke-width="1"
            stroke-dasharray="5 4"
          />
          <text
            :x="PAD.l + innerW + 6"
            :y="r.y"
            dominant-baseline="middle"
            :fill="r.color || '#8c8c8c'"
            class="tc-ref-label"
          >
            {{ r.label }}
          </text>
        </g>

        <!-- 最新点气泡 -->
        <g v-if="lastPoint">
          <circle :cx="lastPoint.x" :cy="lastPoint.y" r="3.5" :fill="color" />
          <circle :cx="lastPoint.x" :cy="lastPoint.y" r="7" :fill="color" fill-opacity="0.18" />
          <!-- 气泡夹在绘图区内，否则会压住右侧阈值标签 -->
          <g :transform="`translate(${Math.min(Math.max(lastPoint.x, PAD.l + 26), PAD.l + innerW - 26)}, ${Math.max(lastPoint.y - 14, 12)})`">
            <rect x="-26" y="-11" width="52" height="17" rx="8.5" :fill="color" />
            <text x="0" y="1.5" text-anchor="middle" fill="#fff" class="tc-bubble">
              {{ fmt(lastPoint.v) }}
            </text>
          </g>
        </g>

        <!-- hover 十字线 -->
        <g v-if="hover">
          <line
            :x1="hover.x"
            :x2="hover.x"
            :y1="PAD.t"
            :y2="PAD.t + innerH"
            stroke="#8c8c8c"
            stroke-width="1"
            stroke-dasharray="3 3"
          />
          <circle :cx="hover.x" :cy="hover.y" r="3" fill="#fff" :stroke="color" stroke-width="1.6" />
        </g>

        <text
          v-if="!points.length"
          :x="PAD.l + innerW / 2"
          :y="PAD.t + innerH / 2"
          text-anchor="middle"
          class="tc-empty"
        >
          {{ loading ? '数据加载中…' : '暂无数据' }}
        </text>
      </svg>

      <div v-if="hover" class="tc-tip" :style="tipStyle">
        <div class="tc-tip-date">{{ hover.d }}</div>
        <div class="tc-tip-value" :style="{ color }">{{ fmt(hover.v) }}</div>
      </div>
    </div>

    <div v-if="bands.length" class="tc-legend">
      <span v-for="b in bands" :key="`lg-${b.label}`" class="tc-legend-item">
        <i :style="{ background: b.line }" />{{ b.label }}
      </span>
    </div>
  </div>
</template>

<style scoped>
.trend-chart {
  margin-top: 10px;
}
.tc-ranges {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-bottom: 6px;
}
.tc-range {
  padding: 3px 10px;
  font-size: 12px;
  line-height: 18px;
  border-radius: 999px;
  border: 1px solid var(--border-color, #e5e5e5);
  background: transparent;
  color: var(--text-secondary, #666);
  cursor: pointer;
  transition: all 0.15s;
}
.tc-range:hover:not(:disabled) {
  border-color: var(--color-primary, #1890ff);
  color: var(--color-primary, #1890ff);
}
.tc-range.active {
  background: var(--color-primary, #1890ff);
  border-color: var(--color-primary, #1890ff);
  color: #fff;
}
.tc-range:disabled {
  opacity: 0.6;
  cursor: default;
}
.tc-canvas {
  position: relative;
  width: 100%;
}
.tc-canvas svg {
  display: block;
  overflow: visible;
}
.tc-band {
  fill-opacity: 0.09;
}
[data-theme='dark'] .tc-band {
  fill-opacity: 0.16;
}
.tc-axis line {
  stroke: var(--border-color, rgba(128, 128, 128, 0.18));
  stroke-width: 1;
}
.tc-axis text {
  font-size: 10px;
  fill: var(--text-secondary, #8c8c8c);
}
.tc-ref-label {
  font-size: 10px;
}
.tc-bubble {
  font-size: 10px;
  font-weight: 600;
}
.tc-empty {
  font-size: 12px;
  fill: var(--text-secondary, #8c8c8c);
}
.tc-tip {
  position: absolute;
  pointer-events: none;
  background: var(--bg-light, #fff);
  border: 1px solid var(--border-color, #eee);
  border-radius: 8px;
  padding: 4px 8px;
  box-shadow: 0 4px 14px rgba(0, 0, 0, 0.14);
  font-size: 11px;
  line-height: 1.5;
  white-space: nowrap;
  z-index: 3;
}
.tc-tip-date {
  color: var(--text-secondary, #8c8c8c);
}
.tc-tip-value {
  font-weight: 600;
}
.tc-legend {
  display: flex;
  flex-wrap: wrap;
  gap: 12px;
  margin-top: 4px;
  font-size: 11px;
  color: var(--text-secondary, #8c8c8c);
}
.tc-legend-item {
  display: inline-flex;
  align-items: center;
  gap: 4px;
}
.tc-legend-item i {
  width: 10px;
  height: 10px;
  border-radius: 2px;
  display: inline-block;
}
</style>
