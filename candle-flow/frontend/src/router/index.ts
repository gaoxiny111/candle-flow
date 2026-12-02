import { createRouter, createWebHistory } from 'vue-router'
import { useConfigStore } from '@/stores/config'

const router = createRouter({
  history: createWebHistory(),
  routes: [
    {
      path: '/',
      name: 'dashboard',
      component: () => import('@/views/DashboardView.vue'),
      meta: { title: '仪表盘', requiresAuth: false },
    },
    {
      path: '/chart/:symbol?',
      name: 'chart',
      component: () => import('@/views/ChartView.vue'),
      meta: { title: 'K线图表', requiresAuth: false },
    },
    {
      // 宽基主力功能已下线；保留旧路径重定向，避免历史链接 404
      path: '/flow',
      redirect: '/',
    },
    {
      path: '/signals',
      name: 'signals',
      component: () => import('@/views/SignalListView.vue'),
      meta: { title: '交易信号', requiresAuth: false },
    },
    {
      path: '/signals/:id',
      name: 'signal-detail',
      component: () => import('@/views/SignalDetailView.vue'),
      meta: { title: '信号详情', requiresAuth: false },
    },
    {
      // 主板战法功能已下线；保留旧路径重定向，避免历史链接 404
      path: '/bull-tactics',
      redirect: '/',
    },
    {
      path: '/high-dividend',
      name: 'high-dividend',
      component: () => import('@/views/HighDividendView.vue'),
      meta: { title: '高股息选股', requiresAuth: false },
    },
    {
      path: '/large-cap',
      name: 'large-cap',
      component: () => import('@/views/LargeCapBoardView.vue'),
      meta: { title: '大盘股基本面', requiresAuth: false },
    },
    {
      // 基本面榜单功能已下线；保留旧路径重定向，避免历史链接 404
      path: '/market-scan',
      redirect: '/',
    },
    {
      path: '/fundamentals',
      redirect: '/large-cap',
    },
    {
      path: '/profit-top',
      name: 'profit-top',
      component: () => import('@/views/ProfitTopView.vue'),
      meta: { title: '榜单', requiresAuth: false },
    },
    {
      path: '/convertible-bonds',
      name: 'convertible-bonds',
      component: () => import('@/views/ConvertibleBondView.vue'),
      meta: { title: '可转债双低', requiresAuth: false },
    },
    {
      path: '/allocation',
      name: 'allocation',
      component: () => import('@/views/AllocationView.vue'),
      meta: { title: '资产配置', requiresAuth: false },
    },
    {
      path: '/backtest',
      name: 'backtest',
      component: () => import('@/views/BacktestView.vue'),
      meta: { title: '形态回测', requiresAuth: false },
    },
    {
      path: '/settings',
      name: 'settings',
      component: () => import('@/views/SettingsView.vue'),
      meta: { title: '系统设置', requiresAuth: false },
    },
    {
      path: '/admin',
      name: 'admin',
      component: () => import('@/views/AdminView.vue'),
      meta: { title: '用户管理', requiresAuth: false },
    },
  ],
})

router.beforeEach((to) => {
  document.title = `${to.meta.title || 'Candle Flow'} - 蜡烛图交易系统`
  if (to.meta.requiresAuth) {
    const cfg = useConfigStore()
    if (!cfg.isAuthenticated) return '/'
  }
})

export default router
