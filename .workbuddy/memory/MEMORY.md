# candle-flow 项目长期记忆（精简索引）

A 股基本面分析系统（FastAPI）。仓库根 `D:\candle-flow(2)\candle-flow`，真实代码在内层 `candle-flow/`。
> **细节全在 `archive/MEMORY-full-2026-10-28.md`（上一版全文）与 `archive/MEMORY-full-2026-10-15.md`、当日 `YYYY-MM-DD.md`。动手改估值/高股息/技术面前必须先读全文版。**

## 口径铁律（摘要）

1. 不改写真实披露值；折减只落 forward 字段；以最新报告期为锚不回退年报，记 `*_period`。
2. 单一比率不否决、惩罚不叠加；新增惩罚前查三重计数。同一判定不两处各算。
3. **不得造第三个总分**：`composite_score` 全站唯一权威。榜单只排序不重算。
4. 改 composite/模块分/风控判定须 bump `SCORING_VERSION`，纯展示层不必；bump 后不得在服务外手动 build（唯一通道 `app/workers/daily_scan.py::build_all()`，工作日 16:35）。
5. 数据源无：审计意见、日均成交额、个股 DDX、北向个股日频、商誉、银行不良率/拨备/资本充足率 → 不得据此打分。
6. 改判据前先 dump payload（写错路径静默 None）：估值分 `valuation.composite_valuation_score`；`valuation.intrinsic_value` 是 dict；ROE 在 `modules.profitability.indicators`（列表）；`market.roe` 不存在。
7. **凡以 PE 为判据先问是行情 TTM(`pe`) 还是 `pe_normal`**（高增/爆款差 2~5 倍）。绝对估值闸门只看 `pe`。
8. 引用 `engine.STRONG_CYCLICAL_INDUSTRIES` 必须「导入模块对象+取属性」（`import app.analysis.engine as _eng`），`from ... import` 会环形导入。
9. 候选池口径统一 `core.bull_tactics.is_main_board`（剔 300/301/688/689/北交所）。
10. 对外「一刀切阈值」提案先全库实测命中率 + 看 TOP50 破坏性；闸门与打分必须自洽，矛盾就如实回报，不得白名单伪造。

## 评分链路

`composite = Σ(模块分×w)/Σw` → risk 限幅 → 双强保护 → value_trap 锁 28 → cashflow_veto 降档 → compliance 强制 E → 事件扣分（≤30）。权重 profit .20/growth .16/solvency .16/**cashflow .32**/valuation .16。评级 ≥85A / 80A- / 74B+ / 70B / 65B- / 55C / 40D / <40E。

估值 `composite_valuation_score` 越高越便宜：五路分派（银行/红利/强周期/成长/通用），`base → haircut(取max) → max(20, base-haircut)`；前端 ≥80 低估 / 75~80 偏便宜 / 60~75 中性 / 40~60 合理偏贵 / <40 偏贵。成长路绝对估值双锁 `_gb_cap` + `_hc`。

## 关键模块位置

- 现金流否决：`cf.score<40` **且** 每股经营现金流<0 才降档（开关 `CASHFLOW_VETO_REQUIRE_NEGATIVE_OCF`）。
- 技术面：`PatternEngine.scan` → `evaluate_confluence` → `tech_score`；`KLINE_LIMIT=180`，比对窗口必须 `kl[-n:]`；左侧防守见全文。
- 分红口径：一律东财财年归集（`dividend_data.fetch_dividend_history` + `dividend_store.compute_profile`），**禁止**按除权日自然年聚合。
- 高股息 `services/high_dividend.py` v23 三档按行业分流（银行只评 C 档）；定位=先过 4 条闸门（非强周期/ROE 不衰减/OCF-NP≥0.7/连续分红≥5年）再比分数，`_resolve_position_gated` 是唯一定档入口；综合分为**纯展示层**。细节见全文。
- **ETF「指数估值」（2026-10-28）**：ETF 无 PE（东财/腾讯不返回 f115）→ 取**所跟踪指数**的 PE 分位。
  唯一可用源是蛋卷 `danjuanfunds.com/djapi/index_eva/detail/{code}`（无需 token；`list` 要登录）。
  代码规约 `SH000300`/`SZ399006`/`HKHSTECH`/`HKHSI`/**`NDX`（裸码）**/`SP500`；`CSNDX`/`USNDX` 全空。
  实现在 `services/index_valuation.py` + 表 `index_valuation`，挂在 `/symbols/valuations` 的 `index_*` 字段；
  分档 <30 低估 / [30,70) 合理 / [70,85] 偏高 / >85 高估（**不采用蛋卷 eva_type**），商品类标「不适用」，纯展示不改 SCORING_VERSION。
- 分红身份唯一实现 `dividend_profile.classify_dividend_asset`（`industry` 必传），四层切勿混用。
- **宏观配置信号（2026-11-30）**：资产配置页顶部「剪刀差 × ERP」四象限面板，纯展示不参与评分/调仓。`services/macro_money_supply.py`（M1/M2 全量历史，2025-01 口径断点）+ `services/macro_erp.py`（ERP=100/PE−10年国债；估值高低**直接按 ERP 绝对水平**（`ERP_HIGH_CUTOFF=4.0`，≥为高位=股票便宜），**禁止用 PE 分位反向代理**（低利率会误判）；四象限判断 `build_signal()`）；表 `macro_money_supply`/`macro_erp`；API `/api/v1/macro/money-supply`、`/allocation-signal`。**数据源坑**：`bond_zh_us_rate()` 默认只到 2021-01，必须传 `start_date`；蛋卷 `bond_yeild` 固定 5% 不可用。
- **A股巴菲特指标（2026-12-02）**：资产配置页独立卡片，`沪深北交易所总市值 / 名义GDP TTM`；`services/macro_buffett.py` + 表 `macro_buffett` + API `/api/v1/macro/buffett`。分子 = 上交所概览（亿元）+ 深交所概览（元÷1e8）+ 北交所官方清单与腾讯行情逐券汇总（字段45总市值，亿元；东财仅备用且必须全覆盖）；分母取统计局季度累计拆单季后最近 4 季。API 必须返回 `market_breakdown_yi={sh,sz,bj}`、`market_coverage.complete=true`，且合计严格等于三家之和；缺一家不发布比值。`<80%` 高仓位/满仓、`[80,120]%` 中性、`>120%` 降仓/止盈。80/120 是经验阈值非巴菲特原文；纯展示、不自动调仓、不 bump 评分版本。禁用停在 2008 的 `macro_china_stock_market_cap`。
- **美林投资时钟（2026-12-02）**：首页 `components/MerrillClock.vue`，`services/macro_clock.py` + 表 `macro_clock` + API `/api/v1/macro/clock`。数据源只能用 `macro_china_pmi()`（官方制造业 PMI，`月份`+`制造业-指数`）与 `macro_china_cpi()`（`全国-同比增长`）——金十系 `*_pmi_yearly`/`*_cpi_yearly` 已停更。**两轴都画动能**（横 PMI−50、纵 CPI 同比近3月/前3月均值差），0 轴即判定边界，图与卡片才自洽；CPI 方向用 3 月均值不用单月。四象限定义只在 `QUADRANTS` 一处。纯展示不 bump 版本。
- **宏观估值走势图（2026-12-02）**：资产配置页两张卡片内各嵌一条历史曲线（区间 3m/6m/1y/3y/5y/10y/all），`services/macro_trend.py` + 表 `macro_trend`（单行 JSON，只存 raw 序列）+ API `/api/v1/macro/trend`；前端 `components/MacroTrendChart.vue` 自绘 SVG（无第三方图表库）。
  - **`stock_buffett_index_lg` 实测可用**（旧记忆写"已失效"是误判）：2005-04 起日度 `收盘价/总市值/GDP` 5258 行；但其总市值比本站官方口径高约 30%，**必须等比锚定**到当日官方比值再用（`history × 官方比值/raw 末值`），否则末端与卡片打架。
  - ERP 历史：`stock_index_pe_lg("沪深300")` 只给月度 PE → 用 `PE_t = PE_m × close_t/close_m`（`stock_zh_index_daily("sh000300")`，点位与乐咕月度严格一致）加密到日度，月末锚点严格等于官方值；再减 `bond_zh_us_rate` 10 年期。
  - **阈值/分带只在后端定义一次**（`ERP_BANDS`/`BUFFETT_BANDS`/`ref_lines`），前端不得另写，否则图与卡片判定打架。
  - 中证全指 `sh000985` 只有 1180 行止于 2016，**不可用**。
  - 画图三坑：computed 当数字用会得 NaN 把整组过滤掉；`yAt` clamp 后用坐标判断可见性会把域外阈值线错标在边框；y 轴须 nice step（1/2/2.5/5×10^n）并 snap，阈值线只在距数据 ≤0.5×span 时拉进视野。

## 环境 / 部署

- 服务器 47.100.175.214（root 免密），`/opt/candle-flow`，DB `backend/data/candle_flow.db`；外部直连 8002 会 502 → ssh 后 curl 本机。
- 部署：PowerShell 工具 cd 内层 `candle-flow/` 跑 `scripts/deploy/push.ps1 -Server 47.100.175.214`；日志 UTF-16LE 用 `iconv` 读；成功= `SETUP_OK` + health 200。
- 本地跑测：`C:/Users/14149/.workbuddy/binaries/python/envs/candleflow/Scripts/python.exe`；读 DB 须 `os.chdir(backend)`；**本地 `factor_snapshots` 0 行** → 量化验证只能在服务器。
- bash shim 缺 dirname，命令前 `export PATH="/c/Users/14149/.workbuddy/binaries/PortableGit/versions/1.2.0/usr/bin:/c/Windows/System32:/c/Windows:$PATH"`；heredoc 写文件被拦 → 用 Write。
- 前端 `node node_modules/vite/bin/vite.js build`（dist 先 `rm -rf`）；API `{code,message,data}`。
- 本地测试基线（2026-12-02）：716 passed / 3 failed / 1 skipped；3 个失败为既有 DCF、银行偿债、主盘过滤用例。
