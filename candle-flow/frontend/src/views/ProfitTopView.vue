<script setup lang="ts">
import ProfitTopBoard from '@/components/ProfitTopBoard.vue'
</script>

<template>
  <div class="rank-page">
    <div class="page-head">
      <div>
        <h1>归母净利润 TOP 100</h1>
        <p class="perspective">看业绩弹性与周期</p>
        <p class="sub">
          按报告期累计的归母净利润排序，右侧附股息率 · ROE · 经营现金流 · 毛利率 · 资产负债率 · 最新价 · PE 百分位。
        </p>
      </div>
    </div>

    <section class="card">
      <ProfitTopBoard :limit="100" />
    </section>
  </div>
</template>

<style scoped>
.rank-page { display: flex; flex-direction: column; gap: var(--space-lg); }
.page-head { display: flex; justify-content: space-between; align-items: flex-start; gap: var(--space-md); flex-wrap: wrap; }
h1 { font-size: 22px; margin-bottom: 4px; }
.perspective { color: #d46b08; font-size: 13px; margin: 0 0 4px; }
.sub { color: var(--text-secondary); font-size: 12px; max-width: 900px; line-height: 1.6; margin: 0; }
</style>
