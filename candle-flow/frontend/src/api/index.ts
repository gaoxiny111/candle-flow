import axios from 'axios'

const api = axios.create({
  baseURL: '/api/v1',
  timeout: 60000,
})

export const AUTH_TOKEN_KEY = 'candle-flow-token'

api.interceptors.request.use((config) => {
  const token = localStorage.getItem(AUTH_TOKEN_KEY)
  if (token) {
    config.headers.Authorization = `Bearer ${token}`
  }
  return config
})

function checkApi<T>(res: { data: ApiResponse<T> }): ApiResponse<T> {
  if (res.data.code !== 200) {
    throw new Error(res.data.message || '请求失败')
  }
  return res.data
}

/** 校验响应并取出 data 载荷（资产配置等新增模块使用） */
function unwrap<T>(res: { data: ApiResponse<T> }): T {
  const envelope = checkApi(res)
  if (envelope.data === null || envelope.data === undefined) {
    throw new Error(envelope.message || '响应无数据')
  }
  return envelope.data
}

export interface ApiResponse<T = unknown> {
  code: number
  message: string
  data: T
  meta?: { page?: number; page_size?: number; total?: number }
}

export interface KlineItem {
  date: string
  open: number
  high: number
  low: number
  close: number
  volume: number
  symbol?: string
  source?: string
}

export interface PatternItem {
  id: number
  symbol: string
  pattern_name: string
  direction: string
  score: number
  candle_date: string
  prev_trend?: string
  confirmation_status: string
}

export interface SignalItem {
  id: number
  symbol: string
  signal_type: string
  signal_level: string
  pattern_name: string
  pattern_date?: string
  pattern_id?: number
  pattern_direction?: string
  confluence_count?: number
  confluence_hits?: string
  confluence_detail?: { name: string; detail: string }[]
  last_price?: number
  prev_close?: number
  change_amount?: number
  change_pct?: number
  quote_date?: string
  entry_price: number
  stop_loss: number
  invalidation_price?: number | null
  take_profit_1?: number
  take_profit_2?: number
  risk_reward_ratio: number
  position_size: number
  capital_at_risk: number
  position_capital_pct?: number | null
  status: string
  created_at: string
  confirmed_at?: string
  closed_at?: string
  close_price?: number
  pnl?: number
  notes?: string
}

export interface RiskResult {
  position_size: number
  risk_reward_ratio: number
  capital_at_risk: number
  risk_distance: number
  take_profit_1?: number
  take_profit_2?: number
  rr_source?: 'target' | 'assumed_2r' | string
  rr_meets_min?: boolean
  assumed_2r?: number | null
  raw_shares?: number | null
  lot_round?: 'up' | 'down' | string
  position_factor?: number
  position_capital_pct?: number | null
  position_notional?: number | null
}

export interface KlineSyncResult {
  synced_count: number
  purged: boolean
}

export const fetchKline = async (symbol: string, pageSize = 500, refresh = false) => {
  const res = await api.get<ApiResponse<KlineItem[]>>('/kline', {
    params: { symbol, page_size: pageSize, refresh },
  })
  return { data: checkApi(res) }
}

export interface LiveQuote {
  symbol: string
  price: number
  prev_close?: number | null
  change?: number | null
  change_pct?: number | null
  open?: number | null
  high?: number | null
  low?: number | null
  volume?: number | null
  quote_date?: string | null
  source?: string
  as_of?: string | null
}

export const fetchLiveQuote = (symbol: string) =>
  api.get<ApiResponse<LiveQuote>>('/kline/quote', {
    params: { symbol },
    timeout: 15000,
  })

export const syncKline = async (symbol: string, force = true) => {
  const res = await api.post<ApiResponse<KlineSyncResult>>('/kline/sync', {
    symbol,
    force,
  })
  return { data: checkApi(res) }
}

export interface TechNarrativeLevel {
  price: number
  source: string
  note: string
}

export interface TechNarrativeFundFlowDay {
  date: string
  main: number | null
  main_ratio: number | null
  xlarge: number | null
  large: number | null
  mid: number | null
  small: number | null
  close: number | null
  chg: number | null
}

export interface TechNarrativeFundFlow {
  as_of: string
  source: string
  updated_at: string
  main: {
    as_of: string
    close: number | null
    chg: number | null
    latest_net: number | null
    latest_ratio: number | null
    net_5d: number | null
    net_10d: number | null
    net_5d_prev: number | null
    ratio_5d_avg: number | null
    streak_days: number
    streak_dir: string
    inflow_days_5d: number | null
    xlarge_5d: number | null
    large_5d: number | null
    series: TechNarrativeFundFlowDay[]
  } | null
  margin: {
    date: string
    balance: number | null
    balance_chg_5d: number | null
    net_5d: number | null
    net_10d: number | null
    net_latest: number | null
    buy_latest: number | null
    balance_ratio: number | null
    short_volume: number | null
    short_chg_5d: number | null
    short_balance: number | null
    series: { date: string; balance: number | null; net: number | null; short_volume: number | null }[]
  } | null
  lhb: {
    date: string
    reason: string
    net_buy: number | null
    buy_amt: number | null
    sell_amt: number | null
    days_ago: number
  } | null
  texts: { main: string; margin: string; lhb: string; stance: string }
}

export interface TechNarrative {
  ok: boolean
  reason?: string
  symbol: string
  name: string
  as_of: string
  close: number
  trend: {
    align: string
    weekly: string
    chg5: number | null
    chg20: number | null
    ma5: number | null
    ma10: number | null
    ma20: number | null
    ma60: number | null
    close: number
    summary: string
  }
  patterns: { date: string; direction: string; name: string; score: number }[]
  guard_note: string
  indicators: {
    macd?: {
      available: boolean
      dif: number
      dea: number
      hist: number
      state: string
      cross: string
      bar_note: string
    }
    rsi: number | null
    rsi_text: string
    stoch?: { k: number; d: number } | null
    boll?: { position: string; mid: number | null; upper: number | null; lower: number | null }
    volume?: { available: boolean; ratio: number; label: string } | null
  }
  levels: { supports: TechNarrativeLevel[]; resistances: TechNarrativeLevel[] }
  fund_flow: TechNarrativeFundFlow | null
  verdict: { short_term: string; mid_term: string; actions: string[] }
  note: string
}

export const fetchTechNarrative = (symbol: string) =>
  api.get<ApiResponse<TechNarrative>>('/kline/tech-narrative', { params: { symbol } })


export const fetchPatterns = (symbol?: string, watchlistOnly = false, symbols?: string[]) =>
  api.get<ApiResponse<PatternItem[]>>('/patterns', {
    params: {
      symbol,
      page_size: watchlistOnly ? 200 : 100,
      watchlist_only: watchlistOnly || undefined,
      symbols: watchlistOnly && symbols?.length ? symbols.join(',') : undefined,
    },
  })

export const scanPatterns = (symbol: string, lookback_days = 60) =>
  api.post<ApiResponse<{ found_count: number }>>('/patterns/scan', { symbol, lookback_days })

export const scanWatchlist = (symbols?: string[]) =>
  api.post<ApiResponse<{ scanned: number; found_count: number; failed: { symbol: string; error: string }[] }>>(
    '/patterns/scan/watchlist',
    {},
    { timeout: 180000, params: { symbols: symbols?.length ? symbols.join(',') : undefined } },
  )

export const fetchSignals = (symbol?: string, status?: string, watchlistOnly = false, symbols?: string[]) =>
  api.get<ApiResponse<SignalItem[]>>('/signals', {
    params: {
      symbol,
      status,
      page_size: watchlistOnly ? 200 : 50,
      watchlist_only: watchlistOnly || undefined,
      symbols: watchlistOnly && symbols?.length ? symbols.join(',') : undefined,
    },
  })

export const confirmSignal = (signal_id: number, action: 'confirm' | 'dismiss') =>
  api.post<ApiResponse<SignalItem>>('/signals/confirm', { signal_id, action })

export interface JobProgress {
  job_id?: string
  kind?: string
  status?: string
  phase?: string
  message?: string
  done?: number
  total?: number
  pct?: number
  result?: unknown
  error?: string | null
}

async function pollJobProgress(
  fetchProgress: () => Promise<{ data: ApiResponse<JobProgress> }>,
  opts?: { intervalMs?: number; timeoutMs?: number },
): Promise<JobProgress> {
  const interval = opts?.intervalMs ?? 1500
  const timeout = opts?.timeoutMs ?? 900000
  const started = Date.now()
  while (Date.now() - started < timeout) {
    const { data } = await fetchProgress()
    const job = data.data || { status: 'empty' }
    if (job.status === 'done' || job.status === 'error') return job
    await new Promise((r) => setTimeout(r, interval))
  }
  throw new Error('任务超时')
}

export const calculateRisk = (params: {
  entry_price: number
  stop_loss: number
  capital: number
  risk_per_trade: number
  take_profit?: number
  lot_round?: 'up' | 'down'
  position_factor?: number
}) => api.post<ApiResponse<RiskResult>>('/risk/calculate', params)

export const fetchConfig = () =>
  api.get<ApiResponse<{
    default_symbol: string
    risk_per_trade: number
    default_capital: number
    has_password?: boolean
    preferred_period?: string
    username?: string | null
    watchlist?: string[]
    membership?: MembershipInfo
  }>>('/config')

export const saveConfig = (body: {
  risk_per_trade?: number
  default_symbol?: string
  preferred_period?: string
}) => api.post('/config', body)

export const setupPassword = (password: string) => api.post('/auth/setup', { password })

export const loginPassword = (phone: string, password: string) =>
  api.post<ApiResponse<{ username: string; token: string; watchlist: string[]; membership?: MembershipInfo }>>(
    '/auth/login',
    { phone, username: phone, password },
  )

export const registerAccount = (phone: string, password: string) =>
  api.post<ApiResponse<{ username: string; token: string; watchlist: string[]; membership?: MembershipInfo }>>(
    '/auth/register',
    { phone, username: phone, password },
  )

export const fetchMe = () =>
  api.get<ApiResponse<{ username: string; token: string; watchlist: string[]; membership?: MembershipInfo }>>('/auth/me')

export interface WatchlistGroup {
  id: string
  name: string
  symbols: string[]
}

export const fetchWatchlist = () =>
  api.get<ApiResponse<{ symbols: string[]; groups?: WatchlistGroup[]; limit?: number }>>('/config/watchlist')

export const saveWatchlist = (body: {
  symbols?: string[]
  add?: string
  remove?: string
  group_id?: string
  group_name?: string
  create_group?: string
  rename_group?: { id: string; name: string }
  delete_group?: string
  move?: { symbol: string; group_id: string }
}) =>
  api.post<ApiResponse<{ symbols: string[]; groups?: WatchlistGroup[]; limit?: number }>>(
    '/config/watchlist',
    body,
  )

export interface MembershipInfo {
  plan: 'free' | 'month' | 'year' | 'lifetime'
  plan_label: string
  is_member: boolean
  expires_at: string | null
  watchlist_limit: number
}

export interface MembershipOffer {
  price_month: string
  price_year: string
  price_lifetime: string
  wechat: string
  alipay_hint: string
  wechat_qr: string
  alipay_qr: string
  note: string
  free_watchlist: number
  member_watchlist: number
  online_wechat?: boolean
  online_alipay?: boolean
}

export const fetchMembershipOffer = () =>
  api.get<ApiResponse<MembershipOffer>>('/membership/offer')

export interface PayOrder {
  trade_order_id: string
  plan: string
  channel: string
  amount: string
  status: string
  pay_url?: string | null
  qrcode_url?: string | null
  paid: boolean
}

export const createPayCheckout = (plan: string, channel: 'wechat' | 'alipay') =>
  api.post<ApiResponse<PayOrder>>('/pay/checkout', { plan, channel })

export const fetchPayOrder = (tradeOrderId: string) =>
  api.get<ApiResponse<PayOrder>>(`/pay/order/${encodeURIComponent(tradeOrderId)}`)

export interface PayClaim {
  id: number
  username: string
  plan: string
  plan_label: string
  amount: string
  note: string
  status: string
  status_label: string
  created_at: string | null
  has_image: boolean
}

export const submitPayClaim = (plan: string, file: File, note = '') => {
  const body = new FormData()
  body.append('plan', plan)
  body.append('note', note)
  body.append('file', file)
  return api.post<ApiResponse<PayClaim>>('/pay/claim', body)
}

export const fetchMyPayClaim = () => api.get<ApiResponse<PayClaim | null>>('/pay/claim/mine')

export const fetchAdminClaims = (adminKey: string, status = 'pending') =>
  api.get<ApiResponse<PayClaim[]>>('/admin/claims', {
    params: { status },
    headers: { 'X-Admin-Key': adminKey },
  })

export const fetchAdminClaimImage = async (adminKey: string, id: number) => {
  const res = await api.get<Blob>(`/admin/claims/${id}/image`, {
    headers: { 'X-Admin-Key': adminKey },
    responseType: 'blob',
  })
  return URL.createObjectURL(res.data)
}

export const reviewAdminClaim = (adminKey: string, id: number, action: 'approve' | 'reject') =>
  api.post<ApiResponse<{ claim: PayClaim; membership: MembershipInfo }>>(`/admin/claims/${id}/review`, {
    admin_key: adminKey,
    action,
  })

export interface AdminUserRow {
  username: string
  is_active: boolean
  watchlist_count: number
  membership: MembershipInfo
  updated_at: string | null
}

export const fetchAdminUsers = (adminKey: string, q = '') =>
  api.get<ApiResponse<AdminUserRow[]>>('/admin/users', {
    params: q ? { q } : undefined,
    headers: { 'X-Admin-Key': adminKey },
  })

export const createAdminUser = (body: {
  admin_key: string
  username: string
  password: string
  plan?: 'free' | 'month' | 'year' | 'lifetime'
  days?: number
}) => api.post<ApiResponse<AdminUserRow>>('/admin/users', body)

export const deleteAdminUser = (adminKey: string, username: string) =>
  api.post<ApiResponse<{ username: string; deleted: boolean }>>('/admin/users/delete', {
    admin_key: adminKey,
    username,
  })

export const setAdminMembership = (body: {
  admin_key: string
  username: string
  plan: 'free' | 'month' | 'year' | 'lifetime'
  days?: number
}) => api.post<ApiResponse<{ username: string; membership: MembershipInfo }>>('/admin/membership', body)

export function apiErrorText(e: unknown, fallback = '请求失败'): string {
  const ax = e as { response?: { status?: number; data?: { detail?: unknown; message?: string } }; message?: string }
  const d = ax.response?.data
  const detail = d?.detail
  if (typeof detail === 'string') return detail
  if (Array.isArray(detail) && detail[0]?.msg) {
    const loc = Array.isArray(detail[0].loc) ? String(detail[0].loc.at(-1)) : ''
    if (loc === 'password') return '口令至少 4 位'
    if (loc === 'phone' || loc === 'username') return '请输入11位手机号，或2–20位用户名'
    if (String(detail[0].msg).toLowerCase().includes('field required')) return '请输入账号和口令'
    return String(detail[0].msg)
  }
  return d?.message || ax.message || fallback
}

export interface BacktestTrade {
  date: string
  exit_date: string
  pattern: string
  direction: string
  entry: number
  stop: number
  exit: number
  r_multiple: number
  result: string
  confluence: string
}

export interface BacktestResult {
  symbol: string
  trades: BacktestTrade[]
  count: number
  wins: number
  win_rate: number
  avg_r: number
  sum_r: number
}

export const fetchBacktest = async (symbol: string) => {
  const res = await api.get<ApiResponse<BacktestResult>>(`/backtest/${encodeURIComponent(symbol)}`, { timeout: 120000 })
  return { data: checkApi(res) }
}


export interface SymbolHit {
  symbol: string
  name: string
  code: string
  market: string
}

export const searchSymbols = async (q: string) => {
  const res = await api.get<ApiResponse<SymbolHit[]>>('/symbols/search', { params: { q } })
  return { data: checkApi(res) }
}

export const resolveSymbolQuery = async (q: string) => {
  const res = await api.get<ApiResponse<{ symbol: string; name: string }>>('/symbols/resolve', { params: { q } })
  return { data: checkApi(res) }
}

export const fetchSymbolNames = async (symbols: string[]) => {
  const res = await api.get<ApiResponse<{ symbol: string; name: string }[]>>('/symbols/names', {
    params: { symbols: symbols.join(',') },
  })
  return { data: checkApi(res) }
}

export interface SymbolValuation {
  symbol: string
  name: string
  price: number | null
  change_pct: number | null
  pe_ttm: number | null
  pe_dynamic: number | null
  pe_percentile: number | null
  pb: number | null
  pb_percentile: number | null
  market_cap: number | null
  dividend_yield?: number | null
  percentiles_pending?: boolean
  /** ETF：所跟踪指数的估值（ETF 自身无 PE，见 backend/services/index_valuation.py） */
  index_code?: string | null
  index_name?: string | null
  index_pe?: number | null
  /** PE 历史百分位 0~100 */
  index_pe_percentile?: number | null
  index_pb?: number | null
  index_pb_percentile?: number | null
  /** 低估 / 合理 / 偏高 / 高估 */
  index_level?: string | null
  index_level_tone?: 'low' | 'mid' | 'high' | 'over' | null
  index_advice?: string | null
  index_date?: string | null
  /** 无法估值时的原因（商品类无 PE / 未匹配指数 / 数据暂缺） */
  index_note?: string | null
  index_valuation_pending?: boolean
}

export const fetchValuations = async (symbols: string[]) => {
  const res = await api.get<ApiResponse<SymbolValuation[]>>('/symbols/valuations', {
    params: { symbols: symbols.join(',') },
    timeout: 20000,
  })
  return { data: checkApi(res) }
}

export interface FundamentalCheck {
  key: string
  label: string
  ok: boolean
  detail: string
}

export interface FundamentalCandidate {
  id: number
  symbol: string
  name: string
  industry: string
  themes: string[]
  report_date: string
  score: number
  roe: number | null
  roe_years_ok: number
  revenue_yoy: number | null
  profit_yoy: number | null
  ocf_ps: number | null
  debt_ratio: number | null
  pe_ttm: number | null
  pb: number | null
  pe_percentile: number | null
  pb_percentile: number | null
  peg: number | null
  price?: number | null
  change_pct?: number | null
  checks: FundamentalCheck[]
  notes: string
  pool_run_id: string
  created_at?: string | null
}

export interface FundamentalTheme {
  id: string
  keywords: string[]
  policy?: boolean
}

export interface ThemeScorecard {
  theme: string
  profit_ok: boolean
  supply_ok: boolean
  policy_ok: boolean
  capital_ok: boolean
  resonance: number
  selected: boolean
  conclusion: string
  score: number
  sample: number
  median_rev: number | null
  median_profit: number | null
  details?: Record<string, string>
  strong_share?: number
}

/** @deprecated use ThemeScorecard */
export type ThemeProsperity = ThemeScorecard

export const fetchFundamentalThemes = async () => {
  const res = await api.get<
    ApiResponse<{ themes: FundamentalTheme[]; defaults: string[]; note: string; auto?: boolean }>
  >('/fundamentals/themes')
  return { data: checkApi(res) }
}

export const fetchFundamentalPool = async () => {
  const res = await api.get<
    ApiResponse<{ pool_run_id: string; count: number; items: FundamentalCandidate[] }>
  >('/fundamentals/pool')
  return { data: checkApi(res) }
}

export interface HighDividendItem {
  code: string
  symbol: string
  name: string
  price?: number | null
  avg_div_yield_3y?: number | null
  avg_div_yield_5y?: number | null
  last_year_yield?: number | null
  consecutive_div_years?: number | null
  last_year_div?: number | null
  payout_ratio?: number | null
  payout_soft?: boolean
  roe?: number | null
  roe_avg_3y?: number | null
  roe_report_date?: string | null
  ocf_to_np?: number | null
  pe_ttm?: number | null
  pb?: number | null
  market_cap?: number | null
  market_cap_yi?: number | null
  /** 申万三级行业名（来源因子库 payload），用于趋势系数的强周期折减 */
  industry?: string | null
  passed?: boolean
  /** 命中档位：A=①普通高股息（非银行），B=②核心资产，C=③银行特赦；null=未命中 */
  tier?: 'A' | 'B' | 'C' | null
  /** 未命中时差距最小的档位，用于展示「距X档还差…」 */
  nearest_tier?: 'A' | 'B' | 'C' | null
  /** 是否银行：走③银行特赦档（PB≤1.0 · 均息≥3.5% · 支付率25~80% · 跳过现金流） */
  is_bank?: boolean
  /** ③档银行综合分（展示层排序）：盈利质量ROE42%+股息稳定22%+现金流13%+估值15%+市值流动性8% */
  bank_rank?: {
    score: number
    position: string
    sub?: Record<string, number>
  } | null
  /** ①②档综合分（池内百分位+绝对质量分各半，再乘趋势系数防高息陷阱）。
   *  ①档池内只跟自己比，②档同理，各自独立成池。 */
  stock_rank?: {
    score: number
    position: string
    raw_score?: number
    pct_score?: number
    abs_score?: number
    trend_coef?: number
    /** 命中「收息底仓」旁路（连续分红+现金流强的大市值龙头） */
    income_anchor?: boolean
    sub?: Record<string, number>
  } | null
  /** ②档核心资产综合分（同上，向后兼容字段） */
  core_rank?: {
    score: number
    position: string
    raw_score?: number
    pct_score?: number
    abs_score?: number
    trend_coef?: number
    /** 命中「收息底仓」旁路（连续分红+现金流强的大市值龙头） */
    income_anchor?: boolean
    sub?: Record<string, number>
  } | null
  /** 净利同比（小数，如 -0.12 = -12%），用于①②档趋势系数；取最新报告期（中报/季报） */
  profit_yoy?: number | null
  /** 净利同比对应的报告期（如 "2026-06-30"） */
  profit_yoy_period?: string | null
  fail_reasons?: string[]
}

export interface HighDividendReport {
  count: number
  matched?: number
  /** 命中①普通高股息档（非银行）的数量 */
  matched_a?: number
  /** 命中②核心资产档的数量 */
  matched_b?: number
  /** 命中③银行特赦档（仅银行）的数量 */
  matched_c?: number
  rejected?: number
  total_matched?: number
  scanned?: number
  deep_scanned?: number
  spot_rejected?: number
  universe?: string
  pool_note?: string
  cached?: boolean
  stale?: boolean
  status?: 'ready' | 'computing' | 'refreshing'
  refresh_started?: boolean
  partial?: boolean
  items: HighDividendItem[]
  notes?: string[]
  thresholds?: Record<string, number>
  wait_hint?: string
  progress?: {
    running?: boolean
    phase?: string
    planned?: number
    done?: number
    deep?: number
    light?: number
  }
}

export const fetchHighDividend = (params?: {
  universe?: 'large_cap' | 'csi_div' | 'all'
  top?: number
  limit?: number
  refresh?: boolean
}) =>
  api.get<ApiResponse<HighDividendReport>>('/fundamentals/high-dividend', {
    params: {
      universe: params?.universe ?? 'large_cap',
      // 默认拉全量缓存，前端本地名称搜索 + 分页
      top: params?.top ?? 5000,
      limit: params?.limit,
      refresh: params?.refresh ?? false,
    },
    timeout: 300000,
  })

export interface LargeCapBoardItem {
  code: string
  symbol: string
  name: string
  price?: number | null
  pe_ttm?: number | null
  pb?: number | null
  market_cap?: number | null
  market_cap_yi?: number | null
  composite_score?: number | null
  final_rating?: string | null
  grade_band?: 'A' | 'B' | 'C' | 'D' | 'E' | 'pending'
  scored?: boolean
  status?: 'ready' | 'pending'
  sector_kind?: string | null
  industry?: string | null
  dividend_yield?: number | null
  dim_scores?: Record<string, number>
  warnings?: string[]
  scoring_version?: string
}

export type LargeCapGrade = 'A' | 'B' | 'C' | 'D' | 'E' | 'pending'

export interface LargeCapBoardReport {
  count: number
  universe_size?: number
  scored_count?: number
  pending_count?: number
  min_cap_yi?: number
  pool_note?: string
  cached?: boolean
  status?: 'ready' | 'computing' | 'partial' | 'refreshing'
  refresh_started?: boolean
  progress?: {
    running?: boolean
    paused?: boolean
    planned?: number
    done?: number
    failed?: number
    started_at?: number
  }
  paused?: boolean
  items: LargeCapBoardItem[]
  groups?: Record<LargeCapGrade, LargeCapBoardItem[]>
  grade_counts?: Record<LargeCapGrade, number>
  notes?: string[]
}

export const fetchLargeCapBoard = (params?: {
  refresh?: boolean
  grade?: 'all' | LargeCapGrade | 'scored'
  pending_limit?: number
  pending_offset?: number
}) =>
  api.get<ApiResponse<LargeCapBoardReport>>('/fundamentals/large-cap-board', {
    params: {
      min_cap_yi: 0,
      top: 6000,
      universe_limit: 6000,
      refresh: params?.refresh ?? false,
      grade: params?.grade ?? 'all',
      pending_limit: params?.pending_limit,
      pending_offset: params?.pending_offset,
    },
    // 已评分精简载荷；未评分分页，避免 60s 超时
    timeout: 45000,
  })

export const pauseLargeCapScoring = () =>
  api.post<ApiResponse<{ progress: LargeCapBoardReport['progress']; paused: boolean }>>(
    '/fundamentals/large-cap-board/pause',
    undefined,
    { timeout: 15000 },
  )

export const resumeLargeCapScoring = () =>
  api.post<ApiResponse<{ progress: LargeCapBoardReport['progress']; paused: boolean }>>(
    '/fundamentals/large-cap-board/resume',
    undefined,
    { timeout: 15000 },
  )

export interface WatchFundamental {
  symbol: string
  name: string
  industry?: string
  themes?: string[]
  report_date?: string
  score: number
  roe: number | null
  roe_avg?: number | null
  roe_years_ok: number
  revenue_yoy: number | null
  profit_yoy: number | null
  deducted_profit_yoy?: number | null
  ocf_ps: number | null
  eps?: number | null
  debt_ratio: number | null
  pe_ttm: number | null
  pb: number | null
  pe_percentile: number | null
  pb_percentile: number | null
  peg: number | null
  track?: 'growth' | 'cyclical' | 'value' | string
  track_label?: string
  dividend_yield?: number | null
  valuation_flag?: string | null
  checks: FundamentalCheck[]
  notes: string
  verdict: string
  verdict_tone: 'strong' | 'mid' | 'weak' | 'na' | string
  metrics: string
}

export const analyzeWatchFundamentals = async (symbols: string[]) => {
  const res = await api.post<
    ApiResponse<{ report_dates: string[]; items: WatchFundamental[] }>
  >('/fundamentals/analyze', { symbols }, { timeout: 180000 })
  return { data: checkApi(res) }
}

export interface AnalysisIndicator {
  name: string
  value: number
  score: number
  level: string
  trend?: string
  industry_avg?: number | null
  weight?: number
  comment?: string
  /** 指标对应报告期，如「2025中报」 */
  period?: string
}

export interface AnalysisModule {
  module_name: string
  score: number | null
  level: string
  indicators: AnalysisIndicator[]
  warnings: string[]
  metadata?: Record<string, unknown>
}

export interface CompPeer {
  symbol: string
  name: string
  pe?: number | null
  pb?: number | null
  market_cap?: number | null
  price?: number | null
}

export interface CompValRange {
  mid?: number
  low: number
  high: number
}

export interface ComparableValuation {
  stock_code: string
  industry?: string
  comparables: CompPeer[]
  avg_pe?: number | null
  avg_pb?: number | null
  median_pe?: number | null
  median_pb?: number | null
  valuation_range: {
    pe_based?: CompValRange
    pb_based?: CompValRange
  }
  target?: {
    net_profit?: number
    net_assets?: number | null
    total_shares?: number
    price?: number | null
  }
  signal?: string | null
  reference_only?: boolean
  warning?: string | null
  peer_count?: number
  insufficient_sample?: boolean
}

export interface FundamentalAnalysisReport {
  symbol: string
  name: string
  industry: string
  report_dates: string[]
  /** 同比等「最新报告期」口径（可能为中报） */
  latest_report?: string | null
  composite_score: number | null
  final_rating: string | null
  /** 五维雷达图数据：维度名 → 分数 */
  dim_scores?: Record<string, number>
  /** 短期（1-2周）多空判断 */
  short_term_view?: { score: number; view: string; signals: string[] }
  /** 中长期多空判断 */
  long_term_view?: { score: number; view: string; signals: string[] }
  /** 现金流得分过低时的一票否决标记 */
  cashflow_veto?: boolean
  /** 公告关键词命中重大合规/生存风险时的一票否决 */
  compliance_veto?: boolean
  major_risks?: {
    fatal?: boolean
    events?: Array<{
      rule_id?: string
      label?: string
      keyword?: string
      title?: string
      notice_date?: string
      url?: string
      source?: string
      severity?: string
    }>
    observe_events?: Array<{
      rule_id?: string
      label?: string
      keyword?: string
      title?: string
      notice_date?: string
      url?: string
      source?: string
      severity?: string
    }>
    event_count?: number
    observe_count?: number
    message?: string
    observe_message?: string
    labels?: string[]
    observe_labels?: string[]
    pledge_ratio?: number | null
    pledge_invalid?: boolean
  }
  peer_sample_ok?: boolean
  modules: Record<string, AnalysisModule>
  valuation: {
    relative?: Record<
      string,
      {
        current?: number
        percentile_5y?: number | null
        percentile_na?: string | null
        signal?: string
        value?: number
        industry_median?: number | null
        growth_rate?: number
        growth_label?: string
        thresholds?: string
        /** 口径说明的自证文案（后端 engine 会对 PEG/红利类指标写入，
         *  例如「成长股/周期底部：负CAGR使PEG失真」）。组件用它展示口径出处。 */
        note?: string | null
      }
    >
    dcf?: {
      intrinsic_value_per_share?: number | null
      margin_of_safety_pct?: number
      note?: string
      assumptions?: Record<string, number>
      /** 是否被口径抑制（如红利资产不适用 DCF）→ 前端隐藏内在价值 */
      suppressed?: boolean
      /** DCF 的角色标记：不适用 / 高成长参考 / 悲观参考 / 跳过 */
      role?:
        | 'high_growth_reference'
        | 'skipped'
        | 'not_applicable_dividend'
        | 'not_applicable_cyclical'
        | 'not_applicable_bank'
        | 'pessimistic_reference'
    }
    /** 内在价值：先分类 → 再选模型 → 最后交叉验证。
     *  展示口径（display_only），不进入任何评分。 */
    intrinsic_value?: {
      /** 分类结果：银行 / 周期 / 红利 / 成长 / 价值（周期 > 红利 > 成长 > 价值，银行特判） */
      style?: 'bank' | 'cyclical' | 'dividend' | 'growth' | 'value'
      /** 分类依据的自证文案 */
      style_reason?: string
      /** 命中的具体分支（如 cyclical_industry / cyclical_volatile / dividend_authoritative） */
      style_matched?: string
      /** 三态留痕：周期股净利同比缺失时为 true（周期位置未判定，但归类仍是周期） */
      partial?: boolean
      intrinsic_value_per_share?: number | null
      /** 是否由 ≥2 个模型交叉得出（否则为单模型参考） */
      cross_model?: boolean
      /** 交叉口径：median=全部可信取中位数；conservative=含不可信模型改取保守侧 min */
      cross_basis?: 'median' | 'conservative' | null
      /** 是否走了保守侧（含高成长 DCF 等不可信模型时为 true） */
      conservative?: boolean
      model_count?: number
      models?: Record<
        string,
        {
          value?: number
          note?: string | null
          reliable?: boolean
          /** 周期锚专有：正常化PE 与 PB-ROE 双锚明细 */
          anchors?: Record<string, number | string | null>
        }
      >
      /** 被标记不可信、仍参与交叉并改取保守侧 min 的模型名。
       *  营收高增压力测试 DCF 不在此列，它在 auxiliary.dcf。 */
      unreliable_models?: string[]
      /** 辅助参考（不入交叉、不影响任何分数）：周期股股息锚，或营收高增压力测试 DCF。
       *  银行 PB-ROE 辅锚额外带 price_lo/price_hi（价格区间）与 pb_lo/pb_hi。 */
      auxiliary?: Record<
        string,
        {
          value?: number
          note?: string | null
          reliable?: boolean
          reason?: string
          price_lo?: number | null
          price_hi?: number | null
          price_mid?: number | null
          pb_lo?: number | null
          pb_hi?: number | null
        }
      >
      margin_of_safety_pct?: number | null
      note?: string | null
      display_only?: boolean
      current_price?: number | null
      bvps_source?: string | null
      eps_normalized_source?: string | null
    }
    comps?: ComparableValuation
    composite_valuation_score?: number
    valuation_rationale?: string
    valuation_score_breakdown?: Array<{ factor: string; points: number; detail?: string }>
    valuation_score_base?: number
    valuation_score_haircut?: number
    value_trap_veto?: boolean
    value_trap_message?: string
    peer_sample_ok?: boolean
  }
  market: {
    price?: number | null
    pe_ttm?: number | null
    pb?: number | null
    pe_percentile?: number | null
    pb_percentile?: number | null
    pe_percentile_na?: string | null
    market_cap?: number | null
    dividend_yield?: number | null
    pe_ttm_basis?: string | null
    pe_ttm_note?: string | null
    eps_normal?: number | null
    eps_normal_lo?: number | null
    eps_normal_hi?: number | null
    pe_normal?: number | null
    pe_normal_lo?: number | null
    pe_normal_hi?: number | null
    pe_normal_note?: string | null
  }
  warnings: string[]
  summary: string
  skipped?: boolean
  skip_reason?: string
}

export const fetchFundamentalAnalysis = async (symbol: string) => {
  const sym = encodeURIComponent(symbol)
  const res = await api.get<ApiResponse<FundamentalAnalysisReport>>(`/analysis/${sym}`, {
    timeout: 180000,
  })
  return { data: checkApi(res) }
}

export const fetchAnalysisBatchProgress = (jobId?: string) =>
  api.get<ApiResponse<JobProgress>>('/analysis/batch/progress', {
    params: { job_id: jobId || undefined },
  })

export const analyzeFundamentalsBatch = async (
  symbols: string[],
  onProgress?: (job: JobProgress) => void,
) => {
  const start = await api.post<
    ApiResponse<{ status: string; job_id?: string; progress?: JobProgress }>
  >('/analysis/batch', { symbols }, { timeout: 60000 })
  const body = checkApi(start).data
  if (!body?.job_id) throw new Error('批量分析启动失败')
  const job = await pollJobProgress(
    async () => {
      const res = await fetchAnalysisBatchProgress(body.job_id)
      if (onProgress && res.data.data) onProgress(res.data.data)
      return res
    },
    { timeoutMs: 600000 },
  )
  if (job.status === 'error') throw new Error(job.error || job.message || '批量分析失败')
  return {
    data: {
      code: 200,
      message: 'success',
      data: (job.result || { items: [], count: 0 }) as {
        items: FundamentalAnalysisReport[]
        count: number
        cached?: number
      },
      meta: null,
    },
  }
}

export const runFundamentalScreen = async (body: {
  themes?: string[]
  auto_themes?: boolean
  top_themes?: number
  pool_size?: number
  roe_min?: number
  growth_min?: number
  debt_max?: number
  pe_pct_max?: number
  pb_pct_max?: number
  peg_max?: number
}) => {
  const res = await api.post<
    ApiResponse<{
      pool_run_id: string
      count: number
      scanned_themes: string[]
      theme_prosperity?: ThemeScorecard[]
      theme_scorecards?: ThemeScorecard[]
      auto_themes?: boolean
      report_dates: string[]
      items: FundamentalCandidate[]
    }>
  >('/fundamentals/screen', body, { timeout: 180000 })
  return { data: checkApi(res) }
}

export type PositionZone = 'bottom' | 'top' | 'mid' | 'conflict'

export interface PositionHit {
  name: string
  date: string
  score: number
  confirmed: boolean
  timeframe: string
}

export interface PositionInfo {
  zone: PositionZone
  label: string
  action: string
  valuation_bias: string
  pe_percentile: number | null
  weekly_patterns: PositionHit[]
  monthly_patterns: PositionHit[]
  notes: string
  error?: string | null
}

export interface PositionedCandidate extends FundamentalCandidate {
  position: PositionInfo
}

export const runFundamentalPosition = async () => {
  const res = await api.post<
    ApiResponse<{
      count: number
      counts: Record<string, number>
      items: PositionedCandidate[]
      note?: string
    }>
  >('/fundamentals/position', {}, { timeout: 180000 })
  return { data: checkApi(res) }
}

export type TacticsStatus =
  | 'ready'
  | 'wait_pullback'
  | 'wait_confirm'
  | 'avoid'
  | 'not_eligible'
  | 'no_signal'

export interface TacticsInfo {
  status: TacticsStatus
  label: string
  action: string
  entry_patterns: Array<{
    name: string
    date: string
    score: number
    confirmed: boolean
    tier: string
    volume_ok: boolean
  }>
  supports: Array<{ name: string; price: number; detail: string }>
  near_support: boolean
  pullback_ok: boolean
  volume_ratio: number | null
  stop_loss: number | null
  stop_basis: string
  entry_hint: string
  zone: string | null
  warnings: string[]
  notes: string
  error?: string | null
}

export interface TacticsCandidate extends FundamentalCandidate {
  tactics: TacticsInfo
  position?: PositionInfo
}

export type HoldAction = 'add' | 'hold' | 'reduce' | 'exit'

export interface HoldInfo {
  action: HoldAction
  label: string
  signals: Array<{ kind: string; reason: string; strength: number }>
  pe_percentile: number | null
  above_ma200: boolean | null
  open_rising_window: boolean
  regime_hint: string
  warnings: string[]
  notes: string
  error?: string | null
}

export interface HoldCandidate extends FundamentalCandidate {
  hold: HoldInfo
}

export interface MarketRegime {
  regime: string
  fundamental: number
  candle: number
  tip: string
  sample?: number
  bull_share?: number
  bear_share?: number
}

export const runFundamentalTactics = async () => {
  const res = await api.post<
    ApiResponse<{
      count: number
      counts: Record<string, number>
      items: TacticsCandidate[]
      iron_rules?: string[]
      note?: string
    }>
  >('/fundamentals/tactics', {}, { timeout: 180000 })
  return { data: checkApi(res) }
}

export const runFundamentalHold = async () => {
  const res = await api.post<
    ApiResponse<{
      count: number
      counts: Record<string, number>
      items: HoldCandidate[]
      regime?: MarketRegime
      iron_rules?: string[]
      note?: string
    }>
  >('/fundamentals/hold', {}, { timeout: 180000 })
  return { data: checkApi(res) }
}

export interface HoldingsRow {
  symbol: string
  name: string
  price?: number | null
  change_pct?: number | null
  pe_ttm?: number | null
  pe_percentile?: number | null
  pb_percentile?: number | null
  hold: HoldInfo
  score?: number
  themes?: string[]
  industry?: string
}

export const fetchHoldingsRules = async () => {
  const res = await api.get<
    ApiResponse<{
      rules: Record<string, string[]>
      iron_rules: string[]
      note: string
    }>
  >('/holdings/rules')
  return { data: checkApi(res) }
}

export const scanHoldings = async (body: { symbols?: string[]; guest_symbols?: string[] }) => {
  const res = await api.post<
    ApiResponse<{
      count: number
      counts: Record<string, number>
      items: HoldingsRow[]
      regime?: MarketRegime
      rules?: Record<string, string[]>
      iron_rules?: string[]
      note?: string
    }>
  >('/holdings/scan', body, { timeout: 180000 })
  return { data: checkApi(res) }
}

export interface ResonanceJobStatus {
  job_id: string
  kind: string
  status: 'running' | 'done' | 'error'
  phase: string
  message: string
  done: number
  total: number
  pct: number
  result: Record<string, unknown> | null
  error: string | null
}

export const fetchHealth = () => api.get<ApiResponse<{ status: string; db: string; akshare: string }>>('/health')


// ── 价量策略（趋势确认 / 反转捕捉）────────────────────────────────────
// **只读**：不参与评分、不改写 composite_score。扫描走后台任务 + 进度轮询。

export interface PvSignalHit {
  key: string
  name: string
  category: 'trend' | 'reversal'
  category_zh: string
  direction: 'bullish' | 'bearish'
  direction_zh: string
  date: string
  /** 距最新一根 K 线的交易日数，0 = 当日仍在生效 */
  bars_ago: number
  reason: string
  metrics: Record<string, number | null>
  /** 回看窗口内该信号的触发次数（去重后被折叠成一条） */
  hits_in_window?: number
}

export interface PvRegime {
  state: 'trend' | 'range' | 'neutral' | 'unknown'
  adx: number | null
  plus_di: number | null
  minus_di: number | null
}

export interface PvTradable {
  exec_hint: string
  pending_next_bar: boolean
  signal_date: string | null
  /** null = 未知 / 无需判定；有值 = 一字板封死代码 */
  blocked: string | null
  blocked_zh: string | null
  next_date: string | null
  limit_pct: number
}

/** 信号处理流水线的裁决结果（补丁一 优先级仲裁 + 补丁二 ADX 环境分流）。
 *  **只读**：不影响任何分数与门槛，仅用于本视图展示与筛选。 */
export interface PvArbItem {
  key: string
  name: string
  category: string
  direction: string
  direction_zh: string
  bars_ago: number | null
  /** 仲裁优先级：≥5 风险类（看空）、3 趋势类、2 反转类 */
  priority: number
  /** 被屏蔽/剔除的原因（仅 dropped 里有） */
  why?: string
}

export interface PvArb {
  /** 策略环境：TREND 趋势市 / RANGE 震荡市 / WEAK 无趋势(空仓) / UNKNOWN 数据不足 */
  env: string
  env_zh: string
  env_known: boolean
  adx: number | null
  /** 裁决：BLACKLIST 黑名单 / SIGNAL 保留信号 / AVOID 规避 / IGNORE 忽略 / STANDBY 空仓观望 */
  verdict: string
  verdict_zh: string
  final: PvArbItem | null
  priority: number | null
  kept: PvArbItem[]
  dropped: PvArbItem[]
  explain: string
  /** 黑名单层（一票否决，先于环境分流与优先级） */
  blacklist?: PvBlacklistHit[]
  blacklist_hit?: boolean
  /** 被黑名单盖住之前、仲裁给出的结论（用于自证「不是没算」） */
  underlying_verdict?: string | null
  underlying_verdict_zh?: string | null
  underlying_explain?: string | null
}

/** 黑名单条件的逐条明细：passed=null 表示该条件缺数据、未纳入判定 */
export interface PvBlacklistCondition {
  key: string
  passed: boolean | null
  detail: string
}

export interface PvBlacklistHit {
  key: string
  name: string
  hit: boolean
  /** or = 任一命中 / and = 全部命中 */
  mode?: string
  /** 命中的条件 key */
  rules: string[]
  conditions: PvBlacklistCondition[]
  /** 有条件缺数据（结论证据不足，需人工复核） */
  partial: boolean
  metrics: Record<string, number | string | null>
  explain: string
  /** 妖股口径的数据对齐信息 */
  data?: {
    turnover_date: string | null
    price_as_of: string | null
    same_day: boolean | null
    turnover_source: string | null
  }
  /** 高开砸盘：intraday 盘中 / closed 盘后复盘 */
  session?: string
}

/** 黑名单汇总（读层返回，含数据源状态） */
export interface PvBlacklistSummary {
  enabled: boolean
  hits: number
  counts: Record<string, number>
  rule_counts: Record<string, number>
  partial: number
  turnover_missing: number
  /** 宇宙内成功取到换手率的只数（覆盖度自证） */
  turnover_covered: number
  snapshot: {
    ok?: boolean
    skipped?: boolean
    source?: string | null
    date?: string | null
    count?: number
    errors?: string[]
  }
}

export interface PvItem {
  symbol: string
  name: string
  industry?: string | null
  market_cap_yi?: number | null
  bars: number
  as_of: string | null
  close: number | null
  insufficient?: boolean
  reason?: string
  regime: PvRegime
  signals: PvSignalHit[]
  latest_signals: string[]
  newest_bars_ago: number | null
  categories: string[]
  counts: { trend: number; reversal: number }
  tradable: PvTradable
  metrics: Record<string, number | null>
  signal_score: number
  limit_pct_used?: number
  price_history?: { date: string; close: number; volume: number }[]
  /** 信号处理流水线结果（缺失 = 旧缓存，前端按「未计算」展示而非 0） */
  arb?: PvArb | null
  arb_verdict?: string | null
  arb_env?: string | null
  arb_signal?: string | null
  arb_signal_name?: string | null
  /** 是否被黑名单一票否决 */
  arb_blacklist?: boolean
  arb_blacklist_keys?: string[]
  /** 命中条件，如 ['yaogu:price', 'yaogu:turnover'] */
  arb_blacklist_rules?: string[]
  /** 基本面综合分（factor_snapshots 只读展示，缺失 = 因子库未覆盖该票） */
  composite_score?: number | null
  /** 基本面评级，如 A / B+ / D */
  final_rating?: string | null
}

export interface PvStats {
  universe: number
  items: number
  no_signal: number
  insufficient: number
  lookback_days: number
  /** 黑名单总开关是否开启（扫描时是否叠加黑名单层） */
  with_blacklist?: boolean
  signal_counts: Record<string, number>
  latest_signal_counts: Record<string, number>
  category_counts: { trend: number; reversal: number }
  regime_counts: Record<string, number>
  /** 裁决计数（只覆盖有信号的票；no_signal 的票等同 IGNORE 未计入） */
  verdict_counts?: Record<string, number>
  /** 策略环境计数（补丁二分流口径） */
  env_counts?: Record<string, number>
  /** 最终裁决命中的信号分布 */
  priority_counts?: Record<string, number>
  /** 黑名单命中只数（按黑名单类型） */
  blacklist_counts?: Record<string, number>
  /** 黑名单命中条件分布（price/turnover/gap/volume/vwap） */
  blacklist_rule_counts?: Record<string, number>
  blacklist_hits?: number
  /** 黑名单判定中「有条件缺数据」的只数 */
  blacklist_partial?: number
  /** 未取到换手率的只数（快照失败/停牌） */
  turnover_missing?: number
  /** 宇宙内成功取到换手率的只数 */
  turnover_covered?: number
  snapshot?: PvBlacklistSummary['snapshot']
  cost: PvCostBreakdown
  built_at: string
}

export interface PvCostBreakdown {
  commission_rate: number
  commission_min_cny: number
  stamp_tax_sell: number
  transfer_fee: number
  slippage_one_side: number
  position_cny: number
  /** 一买一卖合计费率（**小数**，如 0.00302 = 0.302%） */
  round_trip: number
  [k: string]: unknown
}

export interface PvViewData {
  empty?: boolean
  reason?: string
  total?: number
  offset?: number
  top?: number
  items?: PvItem[]
  stats?: PvStats
  /** 黑名单汇总（含数据源状态；enabled=false 表示总开关关闭） */
  blacklist?: PvBlacklistSummary
  index_age_sec?: number
  cost?: PvCostBreakdown
  notes?: string[]
}

export interface PvMeta {
  signals: {
    key: string
    name: string
    category: string
    category_zh: string
    direction: string
    direction_zh: string
    /** 仲裁优先级（补丁一） */
    priority?: number
  }[]
  categories: { key: string; name: string; desc: string }[]
  regimes: { key: string; name: string; desc: string }[]
  /** 策略环境目录（补丁二：交易分流口径，区别于 regimes 的展示口径） */
  envs?: { key: string; name: string; desc: string }[]
  verdicts?: { key: string; name: string; desc: string }[]
  /** 黑名单目录（一票否决层）：妖股 / 高开砸盘 */
  blacklists?: {
    key: string
    name: string
    desc: string
    source: string
    timing: string
    logic: string
    rules: { key: string; detail: string }[]
  }[]
  priority_rule?: { risk: number; trend: number; reversal: number; avoid_at: number }
  /** 完整流水线说明（黑名单 → 环境分流 → 仲裁 → 盘中护栏） */
  pipeline?: string[]
  cost: PvCostBreakdown
  params: Record<string, number>
  scoring_impact: string
}

/** 盘中护栏（高开砸盘）单票结果 */
export interface PvGuardItem {
  symbol: string
  name: string | null
  date?: string
  /** 分时数据日 ≠ 今日（拿的是上一交易日） */
  stale?: boolean
  session?: string
  /** 判据是否适用（数据不足/非交易时段 → false，且**不代表安全**） */
  applicable: boolean
  hit: boolean
  reason?: string
  conditions?: PvBlacklistCondition[]
  metrics?: Record<string, number | null>
  base_vol_info?: { ok?: boolean; days?: number; dates?: string[]; error?: string }
}

export interface PvGuardData {
  empty?: boolean
  reason?: string
  session?: string
  session_zh?: string
  trading_day?: boolean
  data_date?: string | null
  source?: string
  requested?: number
  checked?: number
  applicable?: number
  hits?: number
  hit_symbols?: string[]
  items?: PvGuardItem[]
  errors?: string[]
  thresholds?: { gap_pct: number; vol_k: number; open_minutes: number; base_days: number }
  notes?: string[]
}

export interface PvValidation {
  horizons: number[]
  lookback_days: number
  symbols_evaluated: number
  universe: number
  cost: PvCostBreakdown
  signals: Record<
    string,
    Record<
      string,
      {
        samples: number
        symbols: number
        total_events: number
        blocked: number
        blocked_pct: number | null
        net_mean_pct: number | null
        net_median_pct: number | null
        win_rate_pct: number | null
        excess_mean_pct: number | null
        excess_median_pct: number | null
        excess_win_rate_pct: number | null
        no_baseline: number
        by_regime: Record<string, { n: number; net_mean_pct: number | null; win_rate_pct: number | null }>
        by_year: Record<string, { n: number; net_mean_pct: number | null; win_rate_pct: number | null }>
      }
    >
  >
  trades_sample: {
    symbol: string
    name: string
    signal: string
    signal_name: string
    direction: string
    date: string
    hold: number
    gross_pct: number
    net_pct: number
    excess_pct: number | null
    regime: string
  }[]
  notes: string[]
}

export interface PvQuery {
  category?: string
  signal?: string
  regime?: string
  /** 裁决筛选：BLACKLIST / SIGNAL / AVOID / IGNORE / STANDBY（逗号分隔多值） */
  verdict?: string
  /** 策略环境筛选：TREND / RANGE / WEAK / UNKNOWN */
  env?: string
  /** 剔除裁决为「规避」的标的（= 只看可买入集合） */
  exclude_avoid?: boolean
  /** 剔除黑名单命中的标的（一票否决） */
  exclude_blacklist?: boolean
  latest_only?: boolean
  sort_by?: string
  top?: number
  offset?: number
  industry?: string
  keyword?: string
  min_market_cap_yi?: number | null
  exclude_st?: boolean
}

export const fetchPriceVolumeMeta = async () => {
  const res = await api.get<ApiResponse<PvMeta>>('/strategies/price-volume/meta', { timeout: 20000 })
  return { data: checkApi(res) }
}

export const fetchPriceVolumeView = async (query: PvQuery = {}) => {
  const res = await api.get<ApiResponse<PvViewData>>('/strategies/price-volume', {
    params: {
      category: query.category || undefined,
      signal: query.signal || undefined,
      regime: query.regime || undefined,
      verdict: query.verdict || undefined,
      env: query.env || undefined,
      exclude_avoid: query.exclude_avoid || undefined,
      exclude_blacklist: query.exclude_blacklist || undefined,
      latest_only: query.latest_only || undefined,
      sort_by: query.sort_by || undefined,
      top: query.top,
      offset: query.offset,
      industry: query.industry || undefined,
      keyword: query.keyword || undefined,
      min_market_cap_yi: query.min_market_cap_yi ?? undefined,
      exclude_st: query.exclude_st,
    },
    timeout: 30000,
  })
  return { data: checkApi(res) }
}

/** 盘中护栏（补丁 B：高开砸盘）：逐只核对当日分时，命中即提示规避 */
export const fetchPriceVolumeIntradayGuard = async (
  params: { symbols?: string; top?: number; refresh?: boolean } = {},
) => {
  const res = await api.get<ApiResponse<PvGuardData>>('/strategies/price-volume/intraday-guard', {
    params: {
      symbols: params.symbols || undefined,
      top: params.top,
      refresh: params.refresh || undefined,
    },
    timeout: 60000,
  })
  return { data: checkApi(res) }
}

export const buildPriceVolume = async (params: { lookback_days?: number; include_gem?: boolean; with_blacklist?: boolean; force?: boolean } = {}) => {
  const res = await api.post<ApiResponse<{ status: string; job_id?: string; age_sec?: number }>>(
    '/strategies/price-volume/build',
    null,
    {
      params: {
        lookback_days: params.lookback_days,
        include_gem: params.include_gem || undefined,
        with_blacklist: params.with_blacklist,
        force: params.force || undefined,
      },
      timeout: 30000,
    },
  )
  return { data: checkApi(res) }
}

export const fetchPriceVolumeProgress = async (jobId?: string) => {
  const res = await api.get<ApiResponse<ResonanceJobStatus | { status: string }>>(
    '/strategies/price-volume/progress',
    { params: { job_id: jobId || undefined }, timeout: 15000 },
  )
  return { data: checkApi(res) }
}

export const fetchPriceVolumeValidation = async (
  params: { refresh?: boolean; horizons?: string; symbol_limit?: number; include_gem?: boolean } = {},
) => {
  const res = await api.get<ApiResponse<PvValidation>>('/strategies/price-volume/validation', {
    params: {
      refresh: params.refresh || undefined,
      horizons: params.horizons || undefined,
      symbol_limit: params.symbol_limit ?? undefined,
      include_gem: params.include_gem || undefined,
    },
    timeout: 180000,
  })
  return { data: checkApi(res) }
}

export const fetchPriceVolumeStock = async (symbol: string) => {
  const res = await api.get<ApiResponse<PvItem>>(`/strategies/price-volume/stock/${symbol}`, {
    timeout: 30000,
  })
  return { data: checkApi(res) }
}

/* ------------------------- 资产配置 / 动态平衡 ------------------------- */

export interface AllocationClassOption {
  key: string
  label: string
  min: number
  max: number
  default_proxy: string
}
export interface AllocationOptions {
  classes: AllocationClassOption[]
  instruments: { key: string; label: string }[]
  import_hint: string
}
export interface AllocationRange {
  label: string
  min: number
  max: number
  target: number
}
export interface AllocationConfig {
  id: number
  user_id: string
  ranges: Record<string, AllocationRange>
  deviation_threshold: number
  proxy_symbols: Record<string, string>
  updated_at?: string | null
}
export interface AllocationHolding {
  id?: number
  symbol: string
  name: string
  instrument_type: string
  instrument_label?: string
  asset_class: string
  class_label?: string
  quantity: number
  currency?: string
  fx_rate?: number
  fx_rate_date?: string | null
  cost_price: number
  current_price: number
  prev_price?: number
  prev_price_date?: string | null
  daily_pnl?: number | null
  daily_pct?: number | null
  daily_basis?: string
  daily_data_date?: string | null
  daily_data_age?: number | null
  manual_market_value?: number | null
  market_value?: number
  pnl?: number | null
  pnl_pct?: number | null
  price_source?: string
  price_date?: string | null
  lock_price?: boolean
  note?: string | null
  sort_order?: number
  /** PE 历史百分位（0~100，越低越便宜）：个股取自身分位，基金取跟踪指数分位 */
  pe_percentile?: number | null
  /** 低估 / 合理 / 偏高 / 高估 */
  pe_level?: string | null
  pe_tone?: 'low' | 'mid' | 'high' | 'over' | 'na' | null
  /** 分位来源：跟踪指数 / 个股 */
  pe_source?: string | null
  /** 无 PE 口径或取数失败的原因 */
  pe_note?: string | null
}
export interface AllocationImportRow extends AllocationHolding {
  row: number
  raw_symbol: string
  guessed_type: boolean
  guessed_class: boolean
}
export interface AllocationImportResult {
  rows: AllocationImportRow[]
  warnings: string[]
}
export interface AllocationOcrResult extends AllocationImportResult {
  raw_text: string
}
export interface RebalanceSuggestion {
  symbol: string | null
  name: string | null
  action: 'add' | 'reduce'
  amount: number
  quantity: number
  current_price?: number
  reason: string
}
export interface AllocationClassResult {
  asset_class: string
  class_label: string
  value: number
  pct: number
  target: number
  range_min: number
  range_max: number
  deviation_pp: number
  status: 'ok' | 'watch' | 'alert'
  action: 'buy' | 'sell' | 'hold'
  amount: number
  suggestions: RebalanceSuggestion[]
  holding_count: number
  daily_pnl?: number
  daily_pct?: number | null
  daily_covered?: number
  daily_count?: number
}
export interface TriggeredClass extends AllocationClassResult {
  direction: 'buy' | 'sell'
  current_pct: number
  target_pct: number
}
export interface RebalanceResult {
  calculated_at: string
  total_value: number
  threshold: number
  classes: AllocationClassResult[]
  triggered: TriggeredClass[]
  triggered_count: number
  target_sum: number
  total_daily_pnl?: number
  total_daily_pct?: number | null
  daily_base_value?: number
  daily_covered?: number
  daily_count?: number
  daily_by_class?: Record<string, { daily_pnl: number; daily_pct: number | null; daily_covered: number; daily_count: number }>
  daily_newest_date?: string | null
  daily_oldest_date?: string | null
  daily_stale_count?: number
  daily_note?: string
  note: string
  snapshot_id?: number
  from_snapshot?: boolean
}
export interface AllocationSignal {
  id: number
  snapshot_id: number | null
  asset_class: string
  class_label: string
  direction: 'buy' | 'sell'
  current_pct: number
  target_pct: number
  deviation_pp: number
  amount: number
  suggestions: RebalanceSuggestion[]
  status: string
  created_at: string
  updated_at?: string
}

export const fetchAllocationOptions = async () => {
  const res = await api.get<ApiResponse<AllocationOptions>>('/allocation/options')
  return { data: unwrap(res) }
}
export const fetchAllocationConfig = async () => {
  const res = await api.get<ApiResponse<AllocationConfig>>('/allocation/config')
  return { data: unwrap(res) }
}
export const saveAllocationConfig = async (body: {
  bond_min?: number; bond_max?: number
  core_min?: number; core_max?: number
  satellite_min?: number; satellite_max?: number
  gold_min?: number; gold_max?: number
  deviation_threshold?: number
  proxy_symbols?: Record<string, string>
}) => {
  const res = await api.put<ApiResponse<AllocationConfig>>('/allocation/config', body)
  return { data: unwrap(res) }
}
export const fetchAllocationHoldings = async () => {
  const res = await api.get<ApiResponse<AllocationHolding[]>>('/allocation/holdings')
  return { data: unwrap(res) }
}
export const createAllocationHolding = async (body: AllocationHolding) => {
  const res = await api.post<ApiResponse<AllocationHolding>>('/allocation/holdings', body)
  return { data: unwrap(res) }
}
export const updateAllocationHolding = async (id: number, body: AllocationHolding) => {
  const res = await api.put<ApiResponse<AllocationHolding>>(`/allocation/holdings/${id}`, body)
  return { data: unwrap(res) }
}
export const deleteAllocationHolding = async (id: number) => {
  const res = await api.delete<ApiResponse<{ deleted: number }>>(`/allocation/holdings/${id}`)
  return { data: unwrap(res) }
}
export const bulkSaveAllocationHoldings = async (holdings: AllocationHolding[]) => {
  const res = await api.post<ApiResponse<AllocationHolding[]>>('/allocation/holdings/bulk', { holdings })
  return { data: unwrap(res) }
}
export const parseAllocationImport = async (text: string) => {
  const res = await api.post<ApiResponse<AllocationImportResult>>('/allocation/holdings/import', { text })
  return { data: unwrap(res) }
}
/** 上传持仓截图 → OCR 识别为待核对的预览行（不写库） */
export const ocrAllocationImage = async (file: File) => {
  const form = new FormData()
  form.append('file', file)
  const res = await api.post<ApiResponse<AllocationOcrResult>>('/allocation/ocr', form, {
    headers: { 'Content-Type': 'multipart/form-data' },
    timeout: 180000,
  })
  return { data: unwrap(res) }
}
export const refreshAllocationPrices = async () => {
  const res = await api.post<ApiResponse<{
    refreshed: number; failed: { symbol: string; name: string }[]
    skipped_locked: number; fallback_note: string
  }>>('/allocation/refresh', null, { timeout: 180000 })
  return { data: unwrap(res) }
}
export const calculateAllocation = async (refresh = true) => {
  const res = await api.post<ApiResponse<RebalanceResult>>('/allocation/calculate', { refresh }, { timeout: 180000 })
  return { data: unwrap(res) }
}
export const fetchLatestAllocation = async () => {
  const res = await api.get<ApiResponse<RebalanceResult>>('/allocation/latest', { timeout: 60000 })
  return { data: unwrap(res) }
}
export const fetchAllocationSignals = async (limit = 50, status?: string) => {
  const res = await api.get<ApiResponse<AllocationSignal[]>>('/allocation/signals', {
    params: { limit, status },
  })
  return { data: unwrap(res) }
}
export const setAllocationSignalStatus = async (id: number, status: string) => {
  const res = await api.post<ApiResponse<AllocationSignal>>(`/allocation/signals/${id}/status`, { status })
  return { data: unwrap(res) }
}

/** 宏观 × 估值二维配置信号（纯展示，不参与评分/调仓） */
export interface MacroQuadrant {
  key: string
  name: string
  market: string
  action: string
  detail: string
  tone: 'hot' | 'warn' | 'calm' | 'cold' | 'muted'
  macro?: string
  valuation?: string
}
export interface AllocationMacroSignal {
  macro_state: string
  macro_detail: string
  macro_note: string
  valuation_state: string
  valuation_level: string
  valuation_note: string
  erp_cutoff: number
  scissors: number | null
  scissors_delta: number | null
  scissors_month: string | null
  erp: number | null
  pe: number | null
  pe_percentile: number | null
  bond_yield_10y: number | null
  pe_date: string
  bond_date: string
  quadrant: MacroQuadrant
  quadrants: MacroQuadrant[]
  notes: string[]
}
export interface MoneySupplyRow {
  month: string
  m1_yoy: number | null
  m2_yoy: number | null
  scissors: number | null
  caliber: string
}
export interface MoneySupplyResult {
  rows: MoneySupplyRow[]
  latest: MoneySupplyRow | null
  scissors: number | null
  scissors_delta: number | null
  caliber_cutoff: string
  caliber_note: string
}
export const fetchAllocationMacroSignal = async () => {
  const res = await api.get<ApiResponse<AllocationMacroSignal>>('/macro/allocation-signal', { timeout: 60000 })
  return { data: unwrap(res) }
}
export const fetchMoneySupply = async () => {
  const res = await api.get<ApiResponse<MoneySupplyResult>>('/macro/money-supply', { timeout: 60000 })
  return { data: unwrap(res) }
}

/** A股巴菲特指标（沪深北交易所总市值 / GDP TTM，纯展示，不参与评分、不自动执行调仓） */
export interface BuffettIndicator {
  market_cap_yi: number | null
  market_breakdown_yi: { sh: number | null; sz: number | null; bj: number | null }
  market_coverage: {
    expected: number
    fetched: number
    complete: boolean
    covered: string[]
    missing: string[]
  }
  market_scope: string
  gdp_ttm_yi: number | null
  ratio_pct: number | null
  market_date: string
  gdp_period: string
  updated_at?: string | null
  source: string
  level: string
  signal: MacroQuadrant
  low_cutoff: number
  high_cutoff: number
  note: string
  data_note: string
}
export const fetchBuffettIndicator = async () => {
  const res = await api.get<ApiResponse<BuffettIndicator>>('/macro/buffett', { timeout: 60000 })
  return { data: unwrap(res) }
}

/** 宏观估值走势：ERP 与巴菲特指标的历史序列（含分带与阈值，纯展示） */
export interface MacroTrendBand {
  from: number | null
  to: number | null
  label: string
  color: string
  line: string
}
export interface MacroTrendSeries {
  unit: string
  points: [string, number][]
  bands: MacroTrendBand[]
  ref_lines: { value: number; label: string; color?: string }[]
  stat: {
    first: string | null
    last: string | null
    min: number | null
    max: number | null
    latest: number | null
  }
  note: string
  cutoff_high?: number
  cutoff_low?: number
}
export interface MacroTrendResult {
  range: string
  range_label: string
  ranges: { key: string; label: string }[]
  as_of: string | null
  stale: boolean
  source_errors?: Record<string, string>
  snapshot: {
    buffett_ratio?: number | null
    buffett_date?: string
    erp?: number | null
    erp_date?: string
    bond_yield?: number | null
    pe?: number | null
  }
  erp: MacroTrendSeries
  buffett: MacroTrendSeries
}
export const fetchMacroTrend = async (range = '10y') => {
  const res = await api.get<ApiResponse<MacroTrendResult>>('/macro/trend', {
    params: { range },
    timeout: 90000,
  })
  return { data: unwrap(res) }
}

/** 美林投资时钟：官方制造业 PMI × CPI 同比四象限（纯展示） */
export interface MacroClockQuadrant {
  key: 'recovery' | 'overheating' | 'stagflation' | 'recession'
  name: string
  growth: 'up' | 'down'
  inflation: 'up' | 'down'
  condition: string
  assets: string[]
  action: string
  detail: string
  tone: string
  is_current?: boolean
}
export interface MacroClockPoint {
  month: string
  pmi: number
  cpi: number
  /** PMI − 50，>0 扩张 */
  growth: number
  /** CPI 同比近3月均值 − 前3月均值（pp），>0 上行 */
  inflation: number
  growth_direction: string
  inflation_direction: string
  quadrant: string
}
export interface MacroClockResult {
  available: boolean
  stale: boolean
  as_of: string | null
  updated_at: string | null
  pmi: {
    period: string
    value: number
    prev: number | null
    delta: number | null
    ma3: number | null
    line: number
    state: string
    direction: string
  } | null
  cpi: {
    period: string
    yoy: number
    prev: number | null
    delta: number | null
    ma3: number | null
    ma3_prev: number | null
    momentum: number | null
    state: string
    direction: string
    window: number
  } | null
  growth_momentum: number | null
  inflation_momentum: number | null
  quadrant: MacroClockQuadrant | null
  quadrants: MacroClockQuadrant[]
  history: MacroClockPoint[]
  note: string
  error: string | null
}
export const fetchMacroClock = async (force = false) => {
  const res = await api.get<ApiResponse<MacroClockResult>>('/macro/clock', {
    params: force ? { force: true } : undefined,
    timeout: 90000,
  })
  return { data: unwrap(res) }
}

export interface ProfitTopItem {  rank: number
  code: string
  symbol: string
  name: string
  industry?: string | null
  profit_yuan: number
  profit_yi: number
  report_date: string
}
export interface ProfitTopReport {
  report_date: string
  report_label: string
  unit: string
  metric: string
  limit: number
  items: ProfitTopItem[]
  total_count: number
  note: string
  report_options: { value: string; label: string }[]
}
export const fetchProfitTop = async (params?: { report_date?: string; limit?: number }) => {
  const res = await api.get<ApiResponse<ProfitTopReport>>('/fundamentals/profit-top', {
    params: { report_date: params?.report_date, limit: params?.limit ?? 20 },
    timeout: 60000,
  })
  return { data: unwrap(res) }
}

export type RankMetric = 'profit' | 'roe' | 'ocf' | 'gross_margin' | 'debt_ratio'

export interface RankBoardItem {
  rank: number
  code: string
  symbol: string
  name: string
  industry?: string | null
  value: number
  raw_value: number
  bar_ratio: number
  price?: number | null
  pe_percentile?: number | null
  /** 市净率（PB，元/股 ÷ 每股净资产） */
  pb?: number | null
  /** 静态股息率：最近完整财年每股分红 ÷ 最新价（%） */
  dividend_yield?: number | null
  /** 分红档案对应的最近完整会计年度，如 2025 */
  div_fy?: number | null
  roe?: number | null
  ocf_per_share?: number | null
  gross_margin?: number | null
  debt_ratio?: number | null
  report_date: string
  quality?: {
    deduct_ratio?: number | null
    roe_years_ok?: number | null
    roe_recent?: [number, number][]
    ocf_np?: number | null
    debt_ratio?: number | null
    is_finance?: boolean
  }
}

export interface RankBoardReport {
  metric: RankMetric
  metric_label: string
  perspective: string
  title: string
  unit: string
  value_label: string
  report_date: string
  report_label: string
  limit: number
  items: RankBoardItem[]
  total_count: number
  note: string
  filter_summary?: {
    candidate_count: number
    kept_count: number
    excluded_count: number
    reason_counts: Record<string, number>
  }
  report_options: { value: string; label: string }[]
  metric_options: { value: RankMetric; label: string; perspective: string }[]
}

export const fetchRankBoard = async (params?: {
  metric?: RankMetric
  report_date?: string
  limit?: number
}) => {
  const res = await api.get<ApiResponse<RankBoardReport>>('/fundamentals/rank-board', {
    params: {
      metric: params?.metric ?? 'profit',
      report_date: params?.report_date,
      limit: params?.limit ?? 20,
    },
    timeout: 60000,
  })
  return { data: unwrap(res) }
}

export interface RankBoardsReport {
  report_date: string
  report_label: string
  limit: number
  report_options: { value: string; label: string }[]
  metric_options: { value: RankMetric; label: string; perspective: string }[]
  boards: Record<RankMetric, RankBoardReport>
}

export const fetchRankBoards = async (params?: { report_date?: string; limit?: number }) => {
  const res = await api.get<ApiResponse<RankBoardsReport>>('/fundamentals/rank-boards', {
    params: { report_date: params?.report_date, limit: params?.limit ?? 20 },
    timeout: 90000,
  })
  return { data: unwrap(res) }
}

// ===== 可转债双低筛选 =====

export type ConvertibleBondProfile = 'standard' | 'strict' | 'loose'

export interface ConvertibleBondThresholds {
  max_price: number
  max_premium: number
  min_scale_yi: number
  min_years: number
  min_rating: string
  max_double_low: number
  pool_size: number
  take_profit_price: number
  exclude_st: boolean
  exclude_redeem: boolean
}

export interface ConvertibleBondItem {
  rank: number
  code: string
  name: string
  stock_code?: string | null
  stock_name?: string | null
  price?: number | null
  premium_rt?: number | null
  double_low?: number | null
  pure_bond_value?: number | null
  rating?: string | null
  scale_yi?: number | null
  scale_source?: string | null
  years_left?: number | null
  ytm?: number | null
  ytm_estimated?: boolean
  redeem_status?: string | null
  weight_pct: number
  risk_flags: string[]
  sell_checks: string[]
  stock_quality?: {
    ok: boolean
    unverified: boolean
    reasons: string[]
    metrics: {
      net_profit_yi?: number | null
      deduct_yi?: number | null
      roe_recent?: [number, number][]
    }
  } | null
}

export interface ConvertibleBondReport {
  profile: string
  as_of: string | null
  stale: boolean
  refreshed: boolean
  thresholds: ConvertibleBondThresholds
  stats: {
    total: number
    passed: number
    picked: number
    rejected: Record<string, number>
    fundamental?: {
      checked: number
      excluded: number
      unverified: number
      reason_counts: Record<string, number>
    }
  }
  items: ConvertibleBondItem[]
  portfolio: {
    size: number
    weight_pct: number
    method: string
    names: (string | null)[]
  }
  sell_rules: { rule: string; detail: string }[]
  note: string
  source: string
}

export const fetchConvertibleBondScreen = async (params?: {
  profile?: ConvertibleBondProfile
  max_price?: number
  max_premium?: number
  min_scale_yi?: number
  min_years?: number
  min_rating?: string
  max_double_low?: number
  pool_size?: number
  refresh?: boolean
  fundamental_check?: boolean
}) => {
  const res = await api.get<ApiResponse<ConvertibleBondReport>>('/convertible-bonds/screen', {
    params: { ...params, refresh: params?.refresh || undefined },
    timeout: 120000,
  })
  return { data: unwrap(res) }
}

export const fetchConvertibleBondProfiles = async () => {
  const res = await api.get<ApiResponse<Record<string, ConvertibleBondThresholds>>>(
    '/convertible-bonds/profiles',
  )
  return { data: unwrap(res) }
}

export default api
