# candle-flow 项目长期记忆

A 股基本面分析系统（FastAPI）。仓库根 `D:\candle-flow(2)\candle-flow`，真实代码在内层 `candle-flow/`。
链路：`analysis/financials.py` 取数 → `engine.py` 编排 → `modules/*.py` 打分 → `models/*.py` 估值；技术面 `core/confluence.py` + `services/bull_tactics_service.py` + `services/factor_db.py`。线上 Python 3.13。

> ⚠️ 引用路径前先现网 `ls`/`grep`：`services/market_confluence_service.py`/`market_scan.py` 已不存在；`classify_admission_gate` 全仓无。扫描/闸门落 `services/factor_db.py`。**无 `/fundamentals/factors/rebuild` 端点** —— 因子库唯一通道 `app/workers/daily_scan.py::build_all()`（`candle-flow-daily.timer` 工作日 16:35）。

## 口径铁律（改动必查）

1. 绝不改写真实披露值；折减只落独立 forward 字段。金额走 `cashflow._fmt_yi()`，禁 `:.0f`。
2. 以最新报告期为锚，不回退年报；关键比率记 `*_period`/`*_source` 自证口径。
3. 单一比率不否决；惩罚有限度、禁止叠加（cashflow 权重 / E 档 / veto 降档 / value_trap 锁 28 / compliance 强制 E / risk 乘数限幅 0.25），新增前查三重计数。
4. 指标名/展示值/得分必须同口径；给模块加 ctx 字段须确认 engine.py 真传了。
5. 同一判定不两处各算。本地与服务器结果不同 = 数据可用性分叉，先逐模块比分类 flag。
6. 相对评分保留区分度；模块下限保护留痕（`raw_weighted_score`/`floor_applied`）；分数卡 50~58 先查下限兜底。
7. 代理比率分子为 0 = 数据缺失 → None；行业关键词不是同义词表（银行豁免只认「银行」）。
8. 公告事件扣分用 `_is_release_title()` 语义组合；怀疑数据源出错先外部交叉验证。
9. **方案给的旧综合分/「修改前代码」不可信**，先独立复算/grep 真实代码。外部方案常引用**不存在的函数名**。
10. **不得再造「第三个总分」**：`composite_score` 全站唯一权威；「按投资周期调整」只落筛选参数。
11. 对外榜单只排序不重算、自证覆盖率与分位基准。增量构建跳过须校验 payload 含 `_REQUIRED_SNAPSHOT_KEYS=("profit_yoy","scoring_version")` + `SCORING_VERSION`（`services/factor_db.py`）：改 composite/模块分/**风控判定**须 bump，只改展示层不必。10 月属披露窗口 → 当日 16:35 自动全量重建。bump 后**不要**在服务外手动 build（旧模块常驻内存会写脏快照）；需手动用 `build_all(budget_sec=...)` 且**必须盘后**。
12. SQLite 并发读已开 WAL + busy_timeout=15000（`app/database.py`）；失败结果不进缓存 + 串行重试一次。
13. 数据源无：审计意见、日均成交额、个股 DDX/主力控盘、北向个股日频、商誉、每日行情快照 → 不得提供相关打分/过滤。快照 `market` 仅 `price/pb/pe_ttm/dividend_yield/market_cap/pe_percentile/pb_percentile`。**个股资金面已有**（东财 push2his，仅展示不进分）。
14. **买点信号是「决策」的下游**：过形态共振候选门槛者不停 `neutral`；技术面被左侧防守否决者不得报 `strong_buy`。新增档位须同步前端 `SIGNAL_LABELS`/`signalTone`/`hasSignal`。
15. **改判据前先 dump 真实 payload**。已确认真名：
    - 估值分 → `valuation.composite_valuation_score`（**不是** `valuation.score`）
    - `valuation.intrinsic_value` 是 dict；**`valuation.intrinsic` 不存在且恒 None**；榜单用 `valuation.combined_intrinsic_value`
    - ROE → `modules.profitability.indicators`（name 以 `ROE` 开头）；**`market.roe` 不存在**
    - 相对估值 → `valuation.relative`；`industry` 在 payload **顶层**
    - 表 `factor_snapshots`：`symbol`(带.SH/.SZ)/`composite_score`/`pe_ttm`/`payload`/`built_at`（**无 `updated_at`**）
    - 写错路径不报错，只静默取 None。
16. **行业名必须精确匹配**：线上申万三级（129 个）。强周期用 `engine.STRONG_CYCLICAL_INDUSTRIES`（28 行业/919 只，精确 `in`）。
17. **给读层加字段须同时改三处**：`_LIGHT_SQL` + `_from_payload` + 使用处。
18. **否决类判据防「免检通道」**：任何「先 return None 放行」的分支都须自问是否覆盖本该拦的群体。新增分支用全库「改前 vs 改后」计数验证靶向性。
19. **★ 凡以「PE」为判据，先问：行情 TTM(`pe`) 还是 `pe_normal`（常态/平滑 EPS）？** 两者在高增/爆款票上差 2~5 倍（海光 149 vs 389、寒武纪 175 vs 343、中际旭创 40 vs 216）。`_pe_anchor` 在 `profit_yoy_extreme` 时**被换成 `pe_normal`** → 用它做绝对估值闸门会把「真便宜」判成「极端贵」。**绝对估值闸门只看 `pe`**；`pe_normal` 只修盈利基准。

## 评分链路

`composite = Σ(模块分×w)/Σw` → risk 限幅 → 高成长双强保护 → value_trap 锁 28 → cashflow_veto 降档 → compliance 强制 E → 事件扣分(8×未释放，上限 30)。默认权重 profit .20 / growth .16 / solvency .16 / **cashflow .32** / valuation .16（红利档：profit .20/growth .14/solv .16/cashflow .24/valuation .26）。rating：≥85 A / 80 A- / 74 B+ / 70 B / 65 B- / 55 C / 40 D / <40 E。

**长/短线观点是「信号」不是「评分」**：各自 50 起加减，落 `{score, view, signals}`；`long_score` 被 `min(...,100)` 封顶（无下限）。**不参与 composite** → 改动无需 bump。

## 估值口径（`composite_valuation_score`，越高越便宜）

**五路分派**（`resolve_sector_profile`）：① 银行(`bank_ddm_pb_roe`：股息率吸引力 .40/绝对PB .25/相对同业 .20/资本缓冲 .15) ② 红利/价值(股息率利差 .40/分红确定性 .30/分红现金覆盖 .20/PE-PB分位 .10) ③ 强周期 ④ 成长(基础三因子 + 毛利率溢价/营收增速/动态PE(1Y)/PEG 锚) ⑤ 通用。链路：`base_score = Σ(因子分×w)/max(Σw,1e-9)` → `haircut = max(现金流折减, 周期陷阱折减)` → `final = max(20, base − haircut)`。

**档位 ↔ 估值含义**（前端 `valuationTier` + `VT_LEGEND`）：≥80 低估 / 75~80 偏便宜 / 60~75 中性 / 40~60 合理偏贵 / <40 偏贵。

已落修复：
- **拆除 pe_distorted 自证循环**（`growth_profile.py`）——原会让估值分对 PE 非单调。
- **turnaround 加 PB 底部前提** `CYCLE_TROUGH_PB_MAX=5.0`（用 PB 不用 PE）。
- **PEG 全库恒 None 静默 bug**：真路径 `valuation.relative`；**旧夹具手搓顶层 `relative` 把错误路径固化成期望** → 夹具必须按真实 payload 嵌套构造。PEG 分母禁退化为单期同比（`engine._growth_for_peg` 唯一来源）。
- **周期陷阱折减**（`engine.cycle_trap_hit`）：PE分位≤30 且 PB分位≥70 且 ROE≥15 → 折减 `CYCLE_TRAP_HAIRCUT=12`，与现金流折减取 max，共用 `VALUATION_HAIRCUT_MAX=22`。
- **现金流微利稀释封顶**：每股经营现金流<0.3 且 净利率<5% → 模块分 ≤ `MICRO_PROFIT_CAP=50`（**用每股绝对额不用比率**）。
- **估值软化阶梯**（`_apply_valuation_soften_ladder`）：绝对估值档位决定分位门槛（PE 80~150 要求分位<80、>150 要求<70、PB>8 要求<80）。`_pick_percentile` 兼容三种键，**全库 PE 分位有值率仅 68.6%**。
- **次新熔断**：`services/valuation.py` `MIN_PCTL_SAMPLES=250`，样本不足返回 None（防「上市即高估值→自身历史永远最低分位」）。
- **分位矛盾封顶**（engine，`_add_points("PE历史分位")` 后）：`pe_pct_score>30 且 分位<30` → 封顶 10(PE>150)/30(PE>80)，用 min(当前PE, 常态PE)。
- **银行绝对 PB 专用刻度**：`≤0.40→88 / ≤0.60→78 / ≤0.80→66 / ≤1.00→54 / else 40`（通用刻度会挤压 29 只银行）。
- **红利路权重**：分红 0.10 权重**不动**（提权会普遍抬分）；仅「PE/PB 分位双缺失时退出加权」。**原实现 `base_score` 缺 `/Σw`**（旧权重和恰为 1.00 所以不显形）已修。
- **★成长路绝对估值双锁**（2026-10-14，SCORING_VERSION 2026.10.14.7）：成长路「毛利率溢价/营收增速」可给 88/88 且无绝对估值约束 → 海光 PE149/PB18.5 曾得 75.7「偏便宜」。修：
  1. **因子打折**：由 `pe` 算 `_gb_cap`（>200→40/>100→55/>60→70），毛利率(88/76/65)与营收(88/75/60)逐一 `min(base,_gb_cap)`。
  2. **base 硬封顶**：由 `pe` 算 `_hc`（>200→50/>100→62/>60→74），超则压到 `_hc` 并留痕。
  3. **非对称**：PB 档（>25→50/>15→62/>10→74）**只在 `pe` 未判便宜（None 或 ≥60）时参与**，否则误伤 8 只「PB 高但 PE 便宜」的轻资产高 ROE 票（中际旭创/同花顺/新易盛/长鑫科技）。
  4. **闸门用 `pe` 不用 `_pe_anchor`**（铁律 19）。实测：海光 75.7→**60.0**、寒武纪 66.3→**60.0**、中际旭创 74.2 不动、茅台 81.2 不动。

## 现金流否决「造血闸门」（口径 C）

- **原**：`cf.score < 40` → 降一档 —— 把「OCF 为负（真·造血失效）」与「FCF 覆盖分红不足（OCF 仍净流入）」混同。
- **口径 C**：`cf.score<40` **且** `每股经营现金流<0` 才降档；字段缺失**放行**+留痕。开关 `CASHFLOW_VETO_REQUIRE_NEGATIVE_OCF=True`（`analysis/config/__init__.py`）。
- **实现**（engine.py 三段共享判定）：`_ocf_ps_c`/`_ocf_negative_c`/`_veto_allowed_c` → `_compose` 内 `skip = ... and _veto_allowed_c`（否则出现「既不否决、又不吃 ×0.8」的静默放宽）→ 否决块 `if ... and _veto_allowed_c` 降档 + `elif not _veto_allowed_c` 留痕。
- **实测**：中国建筑 601668→**D**（OCF +0.497）✓释放；钱江摩托/云汉芯城（OCF 负）✓仍降档。全库三口径：A 818/152/130；B 1064/497/312（扩 2.4×，且 trend 全库仅 1117/5190 有值→危险）；**C 516/110/94（仅 42 只 0.8% 迁移）**。
- `meta["ocf_per_share"]` 权威来源（`financials.py:634`）；全库缺 234 只。
- **测试**：`_veto_report` 必须**替换 CashflowAnalyzer.analyze 为低分桩**（`_sample_financials()` 真打 75.5 分进不了 `cf<40`）。开关 patch 要打在 `eng.CASHFLOW_VETO_REQUIRE_NEGATIVE_OCF`（`from ... import` 按值绑定）。

## 分类准入门槛闸门（读层）

**不是一票否决**：只封顶「观察」+ 写理由，**不改写 `composite_score`/技术面读数**。顺序 红利→周期→成长→传统价值；**字段缺失一律放行**。

| 类型 | 判据 | 刻意不看 |
|---|---|---|
| 红利型 | 股息率≥3.5 且 payout≥50 且 OCF 为正 | ROE / 周转率 |
| 周期型 | ① `cycle_trap` ② 矛盾组合：PE分位≥80 且 ROE<6 | — |
| 成长型 | 营收增速≥15 **或** 毛利率≥30 | PE 绝对值 |
| 传统价值型 | ① 矛盾组合 PE分位≥80 且 ROE<6 ② 周转<0.15（**金融业豁免**）③ PE分位≥97 | — |

- **周期型置于成长之前**（周期股常因毛利率高被判成长）。依赖三个 flag 正确 + 快照新口径。
- 2026-09-22 修两洞：周期分支曾因 `cycle_trap` 恒 False → 894 只强周期免检；周转兜底误杀 115 只金融股。全库：新增拦截 160 / 纠正误杀 152 / 净 PASS 3893→3885。

## 技术面共振

- 链路：`PatternEngine.scan` → `evaluate_confluence`（trend/momentum/volatility/volume/structure 五维正交）→ `_combined_score=形态分+有效共振数×6` → 榜单 `tech_score=min(combined,100)`，双阈值 核心持仓/买入候选/观察/淘汰（`CANDIDATE_COMBINED=80`）。
- **四处修复**（confluence.py）：① bullish 且 MA5<MA10<MA20→structure_flaw；② MACD 命中要求 DIF 已在 DEA 正确一侧；③ RSI 命中限 28~48；④ 随机指标需已金叉/死叉。案例 002545 东方铁塔。
- **左侧抄底防守**：`pattern_name ∈ nison_rules.LEFT_SIDE_BULLISH`（17 个左侧反转，**延续**不在内）**且** 收盘<MA60 **且** 量比<`VOL_CONFIRM_MIN=1.2` → structure_flaw（与空头排列同强度，不叠加）。`_scan_job` 回传 `left_side_blocked` → `_overlay_one` 落 `tech_blocker`。
- **对称性**：`pattern_name` 可选，不传则闸门跳过 → backtest/signal/tech_narrative 行为不变；**只有扫描侧传**。
- **KLINE_LIMIT 90→180**（收敛点；180→240 差异 0.0%）。**比对窗口必须 `kl[-n:]`**（`kl[:90]` 会得 65.8% 假差异）。
- **RSI**：看涨 `28~60`（45~60 满权、28~45 降权 0.6），看跌 `40~72`（降权意图 0.6+1.0=1.6 < `MIN_HITS`2.0）。
- **量能动态阈值**：`CV`(近20日，不含今日)→`k=clip(CV/0.35,0.85,1.25)`；放量 `1.5k`/温和 `1.2k`/缩量 `0.78/k`/回调缩量 `0.85/k`。
- **大盘环境只展示不入分**（`services/market_regime.py`，`scoring_impact="none"`）。**PEG 单一来源**：榜单买点信号读 `valuation.relative.PEG.value`。

## 技术面叙述 / 资金面

`services/tech_narrative.py` → `GET /api/v1/kline/tech-narrative?symbol=`：180 根 K 线算 MA/涨跌/周线/MACD/RSI/KDJ/布林/量能/近10日形态/支撑压力。前端 `TechNarrative.vue`。**资金面段**：主力=超大单+大单（东财 fflow klt=101）+ 融资融券 + 龙虎榜，表 `stock_fund_flow_daily`(90天)。**push2his 对新建连接有速率冷却**（~15s）→ 全局锁串行 + 1.5s 间隔 + 优先读库；文案显式「截至 YYYY-MM-DD」。

## 全市场扫描 / 因子库

- `factor_snapshots` 盘后 16:35 预构建（`build_all()`）。**沿用 composite_score，扫描层不重算**；榜单默认仅沪深主板（`include_gem=false`），`MAX_TOP=500`，分页 `offset=`。
- 手动重建只能在服务器跑 `python -m app.workers.daily_scan` 或直调 `build_all()`，**且必须盘后**（盘中会把日内价锁进快照）。
- `kline_data` 只收沪深主板非 ST（3078 只）→ 创业板/科创板/ST 恒显「K线不足」。
- 技术叠加 `technical_overlay()` 复用 `_scan_job` 保证同源；单票缓存 10min、失败不进缓存。
- **共振索引在内存中，服务重启即清空**，需重新 `POST /market-scan/resonance/build`（5-8 分钟/2015 只，409=已在跑）。

## 股息锚「派息可持续性折减」

- `models/intrinsic.py`：`DIVIDEND_TARGET_PAYOUT_PCT=40.0` / `..._BANK=25.0`（**行业差异化**：银行高留存属资本充足率要求，避免 26 只银行全误伤）。
- `dividend_payout_sustainability(...) -> (factor, note)`：`factor=min(1, payout/target)`，**只降不升**；payout 缺失→1.0；note 留痕（**不改写 DPS 原值**）。实测：中国建筑 7.17→**6.14**；大秦铁路(payout 75%)不变；全库 89 降/18 升/银行零变化。

## 分红口径（四层，改动前必须区分）

1. **红利身份判定** `dividend_profile.classify_dividend_asset`（**唯一实现，5 调用点**）。阈值 `HIGH_DIV_YIELD_PCT=5.0`/`SOFT=4.0`/`OBSERVE=3.8`/`HIGH_PAYOUT_PCT=60.0`；`CN_10Y_BOND_YIELD_PCT=1.7`。`industry` **必传**。强周期前置拦截 → `is_dividend_asset=False`+`cyclical_locked=True`。
2. **分红含金量（质量提示）** `modules/cashflow.py`：读 `dividend.fcf_coverage_3y`/`dividend.nonrecurring_3y`。阈值 NONREC 30%/15%、COV 1.0/1.5，基础 `dq_score=78`，**只加一个 weight=1.5 指标，不下调模块分、不设否决**。已外传 `metadata["dividend_quality_score"]`。
3. **分红覆盖校验（直接扣分）** `cashflow.check_dividend_coverage`：**股息率 > `DIV_YIELD_TRIGGER_PCT=5.0`** 才触发，用**当年** FCF/分红。行业阈值 周期 .50/消费 .80/其余 .60。扣分 SEVERE=15/MILD=10。**缺字段放行**。
4. **长线视图收敛**：payout ≥65 +12/≥40 +6/<40 不加/缺失不加；`_dq_low`/`_cf_veto`/`_micro` 任一命中 → long_score 封顶 50 且不给「红利龙头底仓」+8。

**关键区分**：`check_dividend_coverage` 是「当年 FCF/分红」（可负）；`fcf_coverage_3y` 是「近3年累计/当年分红」。勿互相替代。

## 高股息筛选（`services/high_dividend.py`，2026-10-15 双档）

AkShare 实时筛选，默认池 `large_cap`（市值≥200亿，约 600~700 只）。**命中任一一档即入选**（`tier` = "A"/"B"）；两档都不满足仍展示，`nearest_tier` 标「差距更小的那档」，`fail_reasons` 即该档缺失条件。

- **①深度价值档**：PE≤15 · PB≤1.5 · 市值≥200亿 · 连续分红3~5年（5 年窗口内 streak）· 近3年均息≥4% · 近1年息≥3% · 支付率 29%~80% · 近3年ROE均≥8% · 最新ROE≥6% · OCF/净利≥0.8。
- **②大盘成长档**：PE≤30 · PB≤5.0 · 市值≥1000亿 · 连续分红3~5年 · 近3年均息≥3.5% · 近1年息≥2% · 支付率 25%~80% · 近3年ROE均≥15% · 最新ROE≥15% · OCF/净利≥0.8。
- **关键实现**：档位规格集中在 `TIER_SPECS`（键 A/B）→ `_tier_fail_reasons(row, tier)` 参数化判定；`_evaluate_tiers()` 返回 `(tier, nearest, fails)`；**`_fail_reasons()` 保留为①档兼容壳**（旧测试依赖）。
- **★深扫前置必须用双档** `_passes_prefilter_any(pe,pb,cap)`（①PE≤15·PB≤1.5·≥200亿 **或** ②PE≤30·PB≤5·≥1000亿）—— 若仍用旧的 `_passes_hard_pe_pb`（①档口径），②档票（PE 15~30）**根本进不了深扫**，会静默漏掉整个新档位。
- 支付率下限 29%（非 30%）是 2026 年特意下调以释放兴业银行 601166（payout 29.5）；②档下限 25%。
- 排序：①档 → ②档 → 未命中，同档按近3年均息降序。`CACHE_VERSION` v15→**v16**（口径变化必须 bump，否则旧缓存继续返回旧结果）。
- 前端 `HighDividendView.vue`：状态列 + 「档位」列（①深度价值/②大盘成长）+ 筛选 tab（全部/命中/①深度价值/②大盘成长/未命中）+ 头部双档条件说明；未命中列前缀「距①/②档差：」。`api/index.ts` 的 `HighDividendItem` 已有 `tier`/`nearest_tier`，`HighDividendReport` 有 `matched_a`/`matched_b`。

## 生存级风险释放 & 风险事件

- `services/major_risk_events.py`：`SURVIVAL_RELEASE_RULES`+`scan_survival_release()` —— 摘帽股曾永远强制 E+value_trap 锁 28。① 标题须同时含主语线索与解除线索；②「申请撤销」不算；③ 解除日 ≥ 风险公告日；④ face_delist 还须最新简称已去 ST。`audit_opinion_hint` 只取**存活**事件。
- **减持漏判修复**：新增 `all_of` 语义共现（`("减持",) AND ("计划"/"预披露"/"进展"/"减持股份")`），与 `keywords` 是 **OR**。释放须带日期比较；去重前按 `notice_date` 降序。
- **质押率** `major_risks.pledge_ratio` 仅 1702/5254（32.4%）有值 → **不适合一票否决**（`PLEDGE_OBSERVE_RATIO=0.50`）。

## 评估外部方案的标准动作

外部「一刀切阈值」**必须先在 5254 只全库实测命中率**，再看对 **榜单 TOP50** 的破坏性。
- `PE>80` 全库 20.4%；TOP50 命中 6 只、**全是真成长**（一刀切 = 连真成长一起砍）。
- 决定性反证：**中国神华 PE 仅 18.6 但 PE 分位 96** → 分位高 ≠ 泡沫。有效判据是**指标间的矛盾组合**。
- **「技术面权重」类提案一律拒绝**（= 造第三个总分，违反铁律 10）。
- 2026-10-14 实例：外部提案五函数名全不存在；`payout>80 且 FCF<0` 命中 213 只（含大量银行）→ 误杀金融股；`fcf_coverage_3y<0.6` 命中 59 只（多为长周期大盘垫资）。**方向对但方案错**。

## 环境 / 部署 / 测试

- 服务器 47.100.175.214（root 免密），candle-flow.online → cloudflared → **127.0.0.1:8002（不是 8000！）**，应用 `/opt/candle-flow`。**DB 真路径 `/opt/candle-flow/backend/data/candle_flow.db`**。
- **外部访问 8002 会 502** → 必须 ssh 到服务器再 curl 127.0.0.1:8002。
- 部署：**用 PowerShell 工具** cd 内层 `candle-flow/`，跑 `scripts/deploy/push.ps1 -Server 47.100.175.214`（**Bash 调 powershell 被安全拦截**）。日志 UTF-16LE 用 `iconv -f UTF-16LE -t UTF-8` 读。成功 = `SETUP_OK` + health 200。脚本末尾 health 探测偶因重启竞态失败，单独复查 `systemctl is-active`。
- **本地 `backend/venv` 已损坏**（`No pyvenv.cfg`）→ 本地跑不了分析代码；实测脚本 scp 到服务器跑（`sys.path.insert(0,"/opt/candle-flow/backend")`，用 `/opt/candle-flow/backend/.venv/bin/python`，须带 `PYTHONPATH` 否则 `No module named 'app'`）。
- **本地测试用系统 Python 3.11**（`C:/Users/14149/AppData/Local/Programs/Python/Python311/python.exe -m pytest`）。**基线 608 passed / 3 failed / 1 skipped**；3 failed 为既有非回归：`test_dcf_shares_from_market_cap_and_reliability`、`test_solvency_bank_uses_capital_buffer_not_manufacturing_threshold`、`test_bull_tactics.py::test_scan_market_filters_main_board`。判定回归前先临时还原改动复跑这 3 条。
- **脚本读 DB 必须 `os.chdir(backend)`**：DB 走相对路径 `data/candle_flow.db`，在仓库根跑 `_diag_*.py` 会 `unable to open database file`（东财接口挂掉回退因子库时尤其明显）。
- **沙箱拦网络**：ssh/scp 一律 `dangerouslyDisableSandbox` 或已放行。
- bash shim 缺 dirname 会废掉 ls/head/tail：命令前 `export PATH="/c/Users/14149/.workbuddy/binaries/PortableGit/versions/1.2.0/usr/bin:/c/Windows/System32:/c/Windows:$PATH"`。**shim 的 `find` 不可信** → 用 `ls`/`grep -r`。
- **仓库 `.git` 曾损坏（已修）**：补 `mkdir -p .git/refs/{heads,tags}` + `cp .git/index .git/index.corrupt.bak` + `git read-tree HEAD`。**HEAD 很旧** + 大量未提交改动 → 复核用 `git status`（`high_dividend.py`/`HighDividendView.vue` 等仍是未跟踪 `??`）。
- 前端构建 `node node_modules/vite/bin/vite.js build`（成功即证明 SFC 模板可编译）；类型检查 `node node_modules/vue-tsc/bin/vue-tsc.js --noEmit -p tsconfig.json`（**9 条基线错误，无 type-check script**）。API 返回 `{code,message,data}`；健康 `/api/v1/health`。
- **pkill 陷阱**：`pkill -f <pattern>` 会连带匹配执行它的 ssh shell；改用精确 PID 或 `pkill -9 -f` 后独立复查。www-data 拥有的文件 root `rm` 可能失败 → 用 `rm -f` 后 `ls` 确认。
- 长轮询 ssh 会被工具 SIGTERM 掐断 → 拆短查询 + 循环重试。scratch 目录（git 根之外，持久）：`D:\candle-flow(2)\_cf-scratch\`。

## 历史修复沉淀（9 月日志已归档，保留结论）

- **ROIC 口径修复**（`_invested_capital_series`）：原 `invested = 权益 + 有息 − 货币资金全额` → 现金奶牛分母坍缩（宁德时代算到 ROIC 91.7%，2024 曾 113%），外部锚定（中证报 2026H1 8.37%，全资本口径复算 2025 年报 16.5%）证伪。**现金类资产不得全额从投入资本扣除**，须按经营所需留存比例。
- **WACC 两处口径分叉**：`_estimate_wacc_pct`（盈利模块，有息负债率优先）vs `engine._dynamic_wacc`（DCF，只收含应付 `debt_ratio`）。DCF 在 `composite_valuation_score` **之后**构建 → **不影响综合分**，仅展示参考值。
- **可比公司优先用显式同业清单**，行业字符串仅作兜底。
- 现金流/ROIC 判定须带商业模式认知（`is_distribution`）与多期归一化（`cross_cycle_stats`）。**单一比率不做一票否决**。
- 长期文档：`docs/基本面榜单-共振逻辑.md`。
