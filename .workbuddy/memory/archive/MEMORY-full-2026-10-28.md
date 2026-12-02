# candle-flow 项目长期记忆

A 股基本面分析系统（FastAPI）。仓库根 `D:\candle-flow(2)\candle-flow`，真实代码在内层 `candle-flow/`。
链路：`analysis/financials.py` → `engine.py` → `modules/*.py` → `models/*.py`；技术面 `core/confluence.py` + `services/bull_tactics_service.py` + `services/factor_db.py`。线上 Python 3.13。
> 阈值细节/实测数字/弯路记录见 `archive/MEMORY-full-2026-10-15.md` 与当日 `YYYY-MM-DD.md`，需要时再读。
> 引用路径前先 `ls`/`grep`：`market_confluence_service.py`/`market_scan.py` 已不存在；**无 `/fundamentals/factors/rebuild` 端点**（因子库唯一通道 `app/workers/daily_scan.py::build_all()`，`candle-flow-daily.timer` 工作日 16:35）。

## 口径铁律

1. 绝不改写真实披露值，折减只落独立 forward 字段；金额走 `cashflow._fmt_yi()`。
2. 以最新报告期为锚、不回退年报；关键比率记 `*_period`/`*_source`。
3. 单一比率不否决；惩罚不叠加（cashflow 权重 / E 档 / veto 降档 / value_trap 锁 28 / compliance 强制 E / risk 限幅 0.25），新增前查三重计数。
4. 指标名/展示值/得分同口径；给模块加 ctx 字段须确认 engine.py 真传。
5. 同一判定不两处各算；本地与服务器结果不同 = 数据可用性分叉，先逐模块比 flag。
6. 相对评分保留区分度；下限保护留痕；50~58 分先查下限兜底。
7. 代理比率分子为 0 = 数据缺失 → None；行业关键词不是同义词表。
8. 公告事件扣分用 `_is_release_title()` 语义组合。
9. **方案给的旧分/「修改前代码」不可信**，先 grep/复算真实代码。
10. **不得造第三个总分**：`composite_score` 全站唯一权威；「技术面权重」类提案一律拒绝。
11. 榜单只排序不重算。增量构建校验 `_REQUIRED_SNAPSHOT_KEYS` + `SCORING_VERSION`：改 composite/模块分/**风控判定**须 bump，纯展示层不必；bump 后不得在服务外手动 build；10 月披露窗口当日 16:35 自动全量重建。
12. SQLite 已开 WAL + busy_timeout=15000；失败结果不进缓存。
13. 数据源无：审计意见、日均成交额、个股 DDX/主力控盘、北向个股日频、商誉 → 不得提供相关打分。快照 `market` 仅 `price/pb/pe_ttm/dividend_yield/market_cap/pe_percentile/pb_percentile`。
14. **买点信号是决策下游**：过共振候选门槛者不停 `neutral`；被左侧防守否决者不得报 `strong_buy`；新增档位同步前端 `SIGNAL_LABELS`/`signalTone`/`hasSignal`。
15. **改判据前先 dump payload**（写错路径静默 None）：估值分 `valuation.composite_valuation_score`；`valuation.intrinsic_value` 是 dict（`valuation.intrinsic` 恒 None）；榜单用 `valuation.combined_intrinsic_value`；ROE 在 `modules.profitability.indicators`（**列表**，元素 `{'name':'ROE(%)','value':..,'trend':..}`；`market.roe` 不存在）；相对估值 `valuation.relative`；`industry` 在顶层；表 `factor_snapshots` 用 `symbol/composite_score/pe_ttm/payload/built_at`。
16. 行业名精确匹配（申万三级）；强周期用 `engine.STRONG_CYCLICAL_INDUSTRIES`（**`INDUSTRIES` 不是 `INDUSTRIALS`**，28 名 `frozenset`，唯一定义 `engine.py:168`）。**★引用它必须「导入模块对象 + 取属性」**：`import app.analysis.engine as _eng` → `_eng.STRONG_CYCLICAL_INDUSTRIES`；写 `from app.analysis.engine import ...` 会因 `app/analysis/__init__.py` 顶部 `from app.analysis.engine import FundamentalEngine` 构成环形导入，冷启动必抛 `ImportError`。
17. 读层加字段须同改三处：`_LIGHT_SQL` + `_from_payload` + 使用处。
18. 否决类判据防「免检通道」：`return None` 放行分支须自问是否覆盖该拦群体；新增分支用全库改前/改后计数验证靶向性。
19. **★凡以 PE 为判据，先问是行情 TTM(`pe`) 还是 `pe_normal`**（高增/爆款票差 2~5 倍）。`_pe_anchor` 在 `profit_yoy_extreme` 时被换成 `pe_normal` → 绝对估值闸门**只看 `pe`**。
20. **候选池口径统一复用 `core.bull_tactics.is_main_board`**（沪 600/601/603/605、深 000/001/002/003；剔 300/301/688/689/北交所）。
21. 对外「一刀切阈值」提案必须先全库实测命中率 + 看对榜单 TOP50 破坏性。
22. **闸门与打分必须自洽**：分档线由「分数」决定时，客户给的「期望档位表」若与分数分布矛盾（低分期望高档 / 高分期望低档），**单阈值无解**；须如实回报矛盾，不得用白名单硬编码伪造一致。

## 评分链路与估值

`composite = Σ(模块分×w)/Σw` → risk 限幅 → 高成长双强保护 → value_trap 锁 28 → cashflow_veto 降档 → compliance 强制 E → 事件扣分(上限 30)。默认权重 profit .20/growth .16/solvency .16/**cashflow .32**/valuation .16（红利档 cashflow .24/valuation .26）。rating ≥85 A / 80 A- / 74 B+ / 70 B / 65 B- / 55 C / 40 D / <40 E。长/短线是「信号」不参与 composite（改动无需 bump）。

`composite_valuation_score` 越高越便宜，五路分派（`resolve_sector_profile`）：银行 / 红利价值 / 强周期 / 成长 / 通用；`base=Σ(因子×w)/max(Σw,1e-9)` → `haircut=max(现金流折减,周期陷阱折减)` → `final=max(20, base−haircut)`。前端档位 ≥80 低估 / 75~80 偏便宜 / 60~75 中性 / 40~60 合理偏贵 / <40 偏贵。要点：
- 拆 pe_distorted 自证循环；turnaround 加 PB 底部前提 `CYCLE_TROUGH_PB_MAX=5.0`；微利稀释封顶 `MICRO_PROFIT_CAP=50`。
- **PEG 真路径 `valuation.relative`**；分母唯 `engine._growth_for_peg`。
- 周期陷阱 `cycle_trap_hit`：PE分位≤30 且 PB分位≥70 且 ROE≥15 → `CYCLE_TRAP_HAIRCUT=12`，与现金流折减取 max，共用 `VALUATION_HAIRCUT_MAX=22`。
- 软化阶梯 `_apply_valuation_soften_ladder`；次新熔断 `MIN_PCTL_SAMPLES=250`；分位矛盾封顶 10/30；银行绝对 PB 刻度 ≤0.40→88/≤0.60→78/≤0.80→66/≤1.00→54/else 40。
- **★成长路绝对估值双锁**（SCORING_VERSION 2026.10.14.7）：①因子打折 `_gb_cap`(pe>200→40/>100→55/>60→70)；②base 硬封顶 `_hc`(>200→50/>100→62/>60→74)；③PB 档**仅在 `pe` 未判便宜时参与**。

## 现金流否决 / 分类门槛 / 技术面

- **现金流否决口径 C**：`cf.score<40` **且** `每股经营现金流<0` 才降档；字段缺失放行+留痕。开关 `CASHFLOW_VETO_REQUIRE_NEGATIVE_OCF=True`；三段共享 `_ocf_ps_c/_ocf_negative_c/_veto_allowed_c`，`_compose` 内 `skip` 与降档块必须同用该开关。`meta["ocf_per_share"]` 权威来源 `financials.py:634`。
- **分类准入门槛**（读层，只封顶「观察」+写理由，不改 composite；字段缺失放行）：红利(股息率≥3.5 且 payout≥50 且 OCF 正) → 周期(`cycle_trap` 或 PE分位≥80&ROE<6) → 成长(营收增速≥15 或毛利率≥30) → 传统价值(矛盾组合 / 周转<0.15 且非金融 / PE分位≥97)。**周期须在成长之前**。
- **技术面**：`PatternEngine.scan` → `evaluate_confluence` → `_combined_score=形态分+有效共振×6` → 榜单 `tech_score=min(combined,100)`，`CANDIDATE_COMBINED=80`。四处修复：多头排列 MA5<MA10<MA20 → structure_flaw；MACD 须 DIF 在 DEA 正确一侧；RSI 限 28~48；随机指标须已金叉/死叉。**左侧防守**：`LEFT_SIDE_BULLISH` 且 收盘<MA60 且 量比<1.2 → structure_flaw。`KLINE_LIMIT=180`；**比对窗口必须 `kl[-n:]`**。
- **资金面**：表 `stock_fund_flow_daily`（主力=超大单+大单 klt=101）+ 两融 + 龙虎榜；push2his ~15s 冷却 → 全局串行 + 1.5s 间隔 + 优先读库。

## 扫描 / 因子库 / 分红 / 高股息

- `factor_snapshots` 盘后 `build_all()` 预构建，扫描层不重算；榜单默认仅沪深主板（`include_gem=false`），`MAX_TOP=500`。共振索引在内存，重启清空需 `POST /market-scan/resonance/build`。
- **分红四层切勿混用**：①身份 `dividend_profile.classify_dividend_asset`（唯一实现，`industry` 必传，强周期前置拦截）；②质量提示 `modules/cashflow.py`（只加 weight=1.5 指标，不下调）；③覆盖校验 `check_dividend_coverage`（股息率>5% 触发）；④长线收敛（`_dq_low`/`_cf_veto`/`_micro` → long_score 封顶 50）。股息锚 `DIVIDEND_TARGET_PAYOUT_PCT=40`（银行 25）**只降不升**。
- **高股息 `services/high_dividend.py`（v23 三档，按行业分流）**：候选池**仅 A 股主板**（复用 `is_main_board`，闸门在 `_resolve_universe_df`，开关 `MAIN_BOARD_ONLY=True`）。**分流**：银行（`_is_bank_row`：简称含「银行/农商行」+ 例外「张家港行」）只评估 `BANK_TIERS=(C,)`，非银行只评估 `NON_BANK_TIERS=(A,B)`。档位（均需连续分红3~5年）：①普通高股息(非银行) PE≤15·PB≤1.5·≥200亿·均息≥4%·近1年息≥3%·payout 30~80·ROE均≥8%/最新≥6%·**OCF≥0.8 严格执行**；②核心资产 PE≤25·PB≤8·≥1000亿·均息≥3.0%·近1年息≥2%·payout 25~80·ROE均≥12%/最新≥12%·OCF≥0.6；③银行特赦 PE≤15·**PB≤1.0**·≥200亿·均息≥3.5%·近1年息≥3%·payout 25~80·ROE均≥8%/最新≥6%·**跳 OCF**。**深扫前置必须三档取并集** `_passes_prefilter_any`（刻意不按行业分流）。`CACHE_VERSION` **v23**（v22=趋势系数加强周期折减 `SCORE_CYCLICAL_PENALTY=0.06`；**v23=底仓/稳健增强硬过滤闸门**）。线上 v21 实测：全扫 673，命中 43 = A12/B13/C18；银行 13/20。
- **★分红口径（v18 起）**：一律走**东财财年归集** —— `analysis/dividend_data.fetch_dividend_history` + `services/dividend_store.compute_profile`（唯一实现：按 `REPORT_DATE` 把中期 0630 与末期 1231 归入同一会计年度，**只认有末期(1231)的年度**）。**禁止**用除权除息日自然年聚合。支付率 = 最新完整财年 ΣDPS ÷ 该财年**末期 BASIC_EPS**。连续分红年数取东财 `consecutive_years` 后 **`min(..., MAX_DIV_YEARS=5)`**。
- **银行刻意不设免检通道**（2026-10-15 用户裁决）。**数据源不提供不良贷款率/拨备覆盖率/资本充足率** → 银行资产质量**无法**作为闸门。
- **★★高股息三套「综合分」互为镜像，全挂 `_slice_report` 现算（纯展示层，不改 composite 与命中判定）**：
  - **③档银行 `bank_rank`**：ROE42%+股息22%+现金流13%+估值15%+流动性8%；定位 ≥62底仓/≥52增强/≥45观察/低优先；缺维重归一。排序 `_apply_bank_rank`。
  - **①②档 `stock_rank`**（`core_rank` 别名）：同权重 42/22/13/15/8。每因子**池内百分位与绝对质量分各半**（`SCORE_RANK_MIX=0.5`；`SCORE_ABS_BY_TIER`）；支付率 `_payout_health_score`。**归一锚 `raw_score` 中位（`scale=min(58/mid, 1.6)`）——勿锚 `max`**。`final = raw*scale*trend_coef`。
  - **★★定位（v23）—— 先过闸门，再比分数**：`_bottom_gate_reasons(it)` 返回失败原因（空=通过）；`_resolve_position_gated(score, gate_reasons, income_anchor=)` 是**唯一定档入口**：**闸门失败 → 直接「谨慎」（不看分数）**；过闸门才按 `SCORE_POSITIONS` 分档。闸门 4 条（常量 `BOTTOM_*`）：①非强周期（`_is_strong_cyclical(industry)`）②`roe/roe_avg_3y ≥ 0.85`（缺值/分母≤0 保守否决）③`ocf_to_np ≥ 0.7` ④`consecutive_div_years ≥ 5`。档位线 `SCORE_POSITIONS = (58 底仓 / 50 稳健增强 / 42 观察仓 / else 谨慎)`；`POSITION_SOLID_ENHANCE_FLOOR=55.0`。
  - **趋势系数 `_trend_factor(profit_yoy, cash_to_profit, industry=None)`**：利润同比分档（≥5%→1.0 / ≥0→0.95 / ≥-15%→0.85 / ≥-30%→0.70 / else 0.55）× 现金流惩罚（OCF/NP<0.5 扣 0.10、<0.8 扣 0.05）；**强周期再乘 `SCORE_CYCLICAL_PENALTY`**；`max(base,0.4)`；缺值中性 0.95。**★`profit_yoy` 必须取最新报告期（中报/季报），不是年报**（梅花生物 25 年报 +19.7% 但 26H1 -62.6%；浙能 -14.1%→-73.1%）。`_latest_annual_fundamentals` 倒序取第一个有值行，取「扣非净利润增长率(%)」退回「净利润增长率(%)」，**存小数**，记 `profit_yoy_period`；ROE/report_date 仍年报口径。须五处透传 + `_row_to_item` + 前端类型。
  - **★「收息底仓」旁路 `INCOME_ANCHOR`（只升不降，v23 起受闸门约束）**：连续分红≥5年 且 OCF/净利≥1.0 且均息≥4% 且市值≥5000亿 且 trend_coef≥0.70 → 定位「底仓(收息)」。**不得绕过闸门**（`_resolve_position_gated` 内 `if income_anchor and pos not in (POS_BOTTOM, INCOME_ANCHOR["position"])`，只在闸门通过时生效）。
  - 前端 `rankOf()` 三级回退 `it.stock_rank ?? it.core_rank ?? it.bank_rank`；`HighDividendItem` 三者同构（`score/position/raw_score/pct_score/abs_score/trend_coef/income_anchor/sub/industry?`）。
  - **字段映射（用户口径 → 真实）**：`roe_latest`→`roe`；`roe_3y_avg`→**`roe_avg_3y`**；`cf_to_ni`→`ocf_to_np`；`div_years`→`consecutive_div_years`。

## 环境 / 部署 / 测试

- 服务器 47.100.175.214（root 免密），candle-flow.online → cloudflared → **127.0.0.1:8002**，应用 `/opt/candle-flow`，DB `/opt/candle-flow/backend/data/candle_flow.db`。外部直连 8002 会 502 → 必须 ssh 后 curl 本机。
- 部署用 **PowerShell 工具** cd 内层 `candle-flow/` 跑 `scripts/deploy/push.ps1 -Server 47.100.175.214`（Bash 调 powershell 被拦）；日志 UTF-16LE 用 `iconv` 读；成功 = `SETUP_OK` + health 200（末尾 health 偶因竞态失败，单独 `systemctl is-active` 复查）。stage 目录 `$env:TEMP\candle-flow-stage` 是最近一次部署内容的可靠副本。
- **本地跑测/探针用 `C:/Users/14149/.workbuddy/binaries/python/envs/candleflow/Scripts/python.exe`**；服务器用 `/opt/candle-flow/backend/.venv/bin/python`。本地 `backend/venv` 与 `venv_broken_*` 均不可用。跨机传文件：`scp` 在 Windows 下会把远端目标当本地路径解析 → 用 **`tar cz app | ssh host "cd DIR && tar xz"`** 或 `cat f | ssh host "cat > /path"`。服务器跑长探针须 `setsid nohup ... &`。
- **本地测试基线 = `tests/` 全量 634 passed / 3 failed / 1 skipped**；3 failed 为既有非回归（`test_dcf_shares_...`、`test_solvency_bank_...`、`test_bull_tactics.py::test_scan_market_filters_main_board`，均不 import high_dividend）。`test_high_dividend.py` 单独跑须 **58 passed**。
- 脚本读 DB 必须 `os.chdir(backend)`；**本地 `factor_snapshots` 0 行** → 真实数据量化只能在服务器做。沙箱拦网络：ssh/scp 加 `dangerouslyDisableSandbox: true`。
- bash shim 缺 dirname → 命令前 `export PATH="/c/Users/14149/.workbuddy/binaries/PortableGit/versions/1.2.0/usr/bin:/c/Windows/System32:/c/Windows:$PATH"`；shim 的 `find` 不可信，用 `ls`/`grep -r`。**Bash heredoc 写文件被安全拦截** → 用 Write 工具建文件。
- 前端构建 `node node_modules/vite/bin/vite.js build`（dist 需先 `rm -rf` 再 build）；API `{code,message,data}`，健康 `/api/v1/health`。scratch：`D:\candle-flow(2)\_cf-scratch\`。
